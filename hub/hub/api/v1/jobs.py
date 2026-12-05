"""AI Jobs endpoints — CRUD + run for scheduled agent tasks."""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ... import agent_profiles, loop_history, refused_capability, task_attribution
from ... import builds as builds_service
from ...auth import get_project
from ...db.engine import get_session
from ...db.models import (
    Agent,
    AIJob,
    InboundQueueEntry,
    JobRun,
    Loop,
    Project,
    Question,
    Run,
    SpecDocument,
    Task,
)
from ...firing_runs import run_ids_for_firings
from ...loop_ending import ARCHIVED_WITH_JOB_REASON, end_loop
from ...operator_direction import require_operator_direction
from ...scheduler import FiringDecision, cron_day_ambiguity_reason
from ...schemas.jobs import JobCreate, JobResponse, JobRunResponse, JobUpdate, LoopSummary
from ...schemas.tasks import TaskCreate
from ...sse import defer_broadcast, sse_manager
from ...task_transitions import TERMINAL_STATUSES, operator, run_actor
from ...utils import persist_event, short_id
from .tasks import check_task_create, create_task_for_actor, task_stage_reads

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/jobs", tags=["jobs"])


async def _require_agent_job_allowance(
    session: AsyncSession,
    project_id: str,
    agent: Optional[str],
    run_id: Optional[str],
) -> None:
    """Gate agent-originated recurring-work mutations; operator calls have no headers."""
    if agent is None and run_id is None:
        return
    if not agent or not run_id:
        raise HTTPException(status_code=403, detail="Agent job request has incomplete attribution")
    run = await session.get(Run, run_id)
    if run is None or run.project_id != project_id or run.agent != agent or run.status != "running":
        raise HTTPException(status_code=403, detail="Agent job request has stale attribution")
    project = await session.get(Project, project_id)
    if project is None or not project.allow_agent_jobs:
        # Opens (or finds) the operator's question of record and raises the 403 naming it. Every
        # caller invokes this gate as its first statement, so the record's commit carries nothing
        # of the route's own (`a-refused-capability-reaches-the-operator`, task 2.2).
        await refused_capability.refuse_for_project_state(
            session, project_id=project_id, agent=agent, gate=refused_capability.AGENT_JOBS
        )


def _safe_error_summary(exc: Exception) -> str:
    import re

    return re.sub(
        r"(aw_live_[A-Za-z0-9_=-]+|sk-[A-Za-z0-9_=-]+|[A-Za-z0-9_=-]{32,})",
        "<redacted>",
        str(exc),
    )[:500]


async def _record_job_run_failure(
    session: AsyncSession,
    job: AIJob,
    trigger: str,
    exc: Exception,
    requested_by_run_id: Optional[str] = None,
) -> str:
    error_summary = _safe_error_summary(exc)
    run_id = f"run-{short_id()}"
    run = JobRun(
        id=run_id,
        job_id=job.id,
        project_id=job.project_id,
        fired_at=datetime.now(timezone.utc),
        status="failed",
        trigger=trigger,
        session_id=job.last_session_id if job.session_mode == "resume" else None,
        error_summary=error_summary,
        requested_by_run_id=requested_by_run_id,
    )
    session.add(run)
    await persist_event(
        session,
        job.project_id,
        "job_run_failed",
        {
            "job_id": job.id,
            "job_name": job.name,
            "agent": job.agent,
            "trigger": trigger,
            "job_run_id": run_id,
            "error_summary": error_summary,
        },
        agent=job.agent,
        severity="error",
    )
    await session.commit()
    return run_id


def _loop_opts_in(purpose: Optional[str], stop_at, stop_when_queue_empties: Optional[bool]) -> bool:
    """Design D6's "at least one field" rule — a bare default does not opt a job in."""
    return purpose is not None or stop_at is not None or stop_when_queue_empties is True


async def _check_initial_tasks(
    session: AsyncSession, project_id: str, bodies: List[TaskCreate]
) -> None:
    """Refuse the whole create if any `initial_tasks` entry would be refused (F414).

    Asks `check_task_create` of each entry, plus the one refusal it cannot see: two entries naming
    the same id, where the second insert collides with the first. The refusal names the entry.
    """
    seen: Dict[str, int] = {}
    for index, task_body in enumerate(bodies):
        try:
            if task_body.id and task_body.id in seen:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Task id '{task_body.id}' is also given to initial_tasks"
                        f"[{seen[task_body.id]}]"
                    ),
                )
            await check_task_create(session, project_id, task_body)
        except HTTPException as refusal:
            raise HTTPException(
                status_code=refusal.status_code,
                detail=(
                    f"initial_tasks[{index}] ({task_body.title!r}): {refusal.detail}. "
                    "Nothing was created."
                ),
            ) from refusal
        if task_body.id:
            seen[task_body.id] = index


async def _document_id_for(
    session: AsyncSession, project_id: str, spec_document_id: Optional[str]
) -> Optional[str]:
    """The document id a loop stores, given the id or the path an agent knows it by (F451).

    Tasks carry `spdoc-…` ids and `_adopt_document_tasks` compares strings, so a loop that stored a
    path adopted nothing for good and slipped past `_check_spec_document_conflict` beside a loop on
    the same document by id. A path is resolved to its id; a `spec/` path that names no document is
    refused. Any other value is stored as given, as before.
    """
    if spec_document_id is None:
        return None
    value = spec_document_id.strip()
    if not value.startswith("spec/"):
        # The request accepts a path's length (255); the loop stores an id (64).
        if len(value) > 64:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"spec_document_id '{value[:80]}…' is neither a document id (at most 64 "
                    "characters) nor a path beginning 'spec/'"
                ),
            )
        return value
    document_id = (
        await session.execute(
            select(SpecDocument.id).where(
                SpecDocument.project_id == project_id, SpecDocument.path == value
            )
        )
    ).scalar_one_or_none()
    if document_id is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"spec_document_id '{value}' names no specification document in this project; "
                "give the document's id (spdoc-…) or the path of a document the Hub knows"
            ),
        )
    return document_id


async def _check_spec_document_conflict(
    session: AsyncSession,
    project_id: str,
    spec_document_id: Optional[str],
    *,
    exclude_loop_id: Optional[str] = None,
) -> None:
    """Design D1: a document already claimed by one loop cannot be claimed by a second.

    A no-op re-declare of a loop's own existing document must not 409 against itself, hence
    `exclude_loop_id` on the update path.

    An **archived** loop does not conflict (F53). Before this, a loop that never fired a single
    turn — created with the wrong agent, archived, replaced — permanently and irrevocably kept the
    document: no second loop could ever be created against it again, a real consequence reproduced
    live from three ordinary API calls, not a hypothetical. Excluding archived loops here does not
    by itself move the tasks the dead loop adopted: `_adopt_document_tasks` does that, at the
    successor's claim, for every task the dead loop had not finished.

    A loop that has *ended* but is not archived still holds its document, here and in the partial
    unique index: archiving is the operator's statement that the loop is finished with it.
    """
    if spec_document_id is None:
        return
    q = select(Loop).where(
        Loop.project_id == project_id,
        Loop.spec_document_id == spec_document_id,
        Loop.archived_at.is_(None),
    )
    result = await session.execute(q)
    conflicting = result.scalars().first()
    if conflicting is not None and conflicting.id != exclude_loop_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"document '{spec_document_id}' is already claimed by loop '{conflicting.id}'",
        )


async def _check_agent_exists(session: AsyncSession, project_id: str, agent: str) -> None:
    """A job naming an agent this project does not have is refused when written (F33).

    Measured 2026-08-25: `POST /jobs` naming `nobody` returned `201`, enabled, with `next_run` set —
    and then failed every five minutes forever, filling the history the operator is meant to read.
    The neighbouring cron check on this same route refuses a malformed expression at creation.

    **This is deliberately not the unconditional check the finding assumed was possible.** A cron
    expression is well-formed or it is not, and nothing later changes the answer. Agent existence is
    not that kind of fact here: `list_agents` builds the roster from synced session data, `Agent`
    rows, and a 24-hour window of messages, heartbeats, outputs and task assignees. An agent can
    legitimately be named before any of those exist — a job created before the watchdog first syncs
    is the ordinary bootstrap order, not a mistake.

    So this refuses the case that is actually diagnosable: the project **has** a roster and the name
    is not on it, which is a typo. A project with nothing known yet is left alone, because there is
    no evidence to refuse on and inventing some would break the create-before-sync order.

    The roster is named in the refusal, bounded, because the fix is nearly always a name the
    operator already has. An archived agent is refused separately: it exists, and "does not exist"
    would send the operator looking for something they would never find — the same class of wrong
    answer this check exists to end.
    """
    from .agents import _get_session_data

    rows = (
        (await session.execute(select(Agent).where(Agent.project_id == project_id))).scalars().all()
    )
    folded = {row.name: row.folded_into for row in rows if row.folded_into}
    if agent in folded:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=agent_profiles.folded_detail(agent, folded[agent]),
        )
    archived = {row.name for row in rows if row.lifecycle == "archived"}
    known = {row.name for row in rows if row.lifecycle != "archived"}

    session_data = await _get_session_data(project_id, session)
    # An archived agent stays on the synced roster; it must not count as present again here.
    known.update(set((session_data or {}).get("agents", {}).keys()) - archived)

    if agent in known:
        return
    if agent in archived:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"agent '{agent}' is archived, so a job for it would never run. "
                f"Unarchive it, or name a different agent."
            ),
        )
    if not known:
        # Nothing is known about this project's agents yet, so there is no roster to contradict.
        return

    listed = ", ".join(sorted(known)[:10])
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=(
            f"agent '{agent}' is not one of this project's agents, so this job could only ever "
            f"fail. On the roster: {listed}."
        ),
    )


async def _adopt_document_tasks(session: AsyncSession, project_id: str, loop: Loop) -> int:
    """Take ownership of tasks already materialised from the document this loop claims (F28).

    `spec_tasks.materialise()` stamps `loop_id` on each task as it creates it, resolving the owning
    loop by the document. Its comment states the assumption plainly — *"the binding was fixed at
    loop-creation time"* — and that holds only when the loop already exists at approval.

    Approve first and build the flow second and nothing back-fills, so the tasks carry
    `spec_document_id` and a null `loop_id` while every loop-queue query reads `Task.loop_id`
    (`scheduler.py:314, 327, 644, 1305, 1569`). Measured 2026-08-25: the flow was accepted, the
    claim succeeded, and its queue was empty permanently, with no error and no stall reason.

    Adopting here makes the build order stop mattering, which is better than documenting a trap.
    Takes tasks nobody owns, and the **unfinished** tasks of an *archived* loop (F53): a replacement
    loop must see the work its predecessor left, and an `approved` or `rejected` task stays with the
    loop that ran it. A live loop's tasks are never taken; the caller has just passed
    `_check_spec_document_conflict`, so no live loop holds this document anyway. An adopted task
    keeps its assignee.

    A move out of an archived loop is recorded as a `loop_tasks_adopted` event against both loops
    (design D6), inside the caller's transaction, so a claim that rolls back leaves neither the
    move nor the event. Tasks nobody owned move without one: no loop's history lost anything.

    Returns how many tasks were adopted, which is `0` in the ordinary create-then-approve order
    because there is nothing to adopt yet.
    """
    if loop.spec_document_id is None:
        return 0
    gone = select(Loop.id).where(Loop.project_id == project_id, Loop.archived_at.is_not(None))
    of_the_document = (
        Task.project_id == project_id,
        Task.spec_document_id == loop.spec_document_id,
        or_(
            Task.loop_id.is_(None),
            and_(Task.loop_id.in_(gone), Task.status.not_in(TERMINAL_STATUSES)),
        ),
    )
    left_behind = (
        await session.execute(
            select(Task.loop_id, Task.id)
            .where(*of_the_document, Task.loop_id.is_not(None))
            .order_by(Task.id)
        )
    ).all()
    result = await session.execute(update(Task).where(*of_the_document).values(loop_id=loop.id))
    moved: Dict[str, List[str]] = {}
    for from_loop, task_id in left_behind:
        moved.setdefault(from_loop, []).append(task_id)
    for from_loop, task_ids in moved.items():
        data = {"from_loop": from_loop, "to_loop": loop.id, "task_ids": task_ids}
        for owner in (from_loop, loop.id):
            await persist_event(
                session,
                project_id,
                "loop_tasks_adopted",
                data,
                loop_id=owner,
                commit=False,
            )
    return result.rowcount or 0


async def _adopt_and_record(
    session: AsyncSession, project_id: str, loop: Loop, by: Dict[str, Any]
) -> int:
    """`_adopt_document_tasks`, plus the one `loop_tasks_added` entry for the tasks nobody owned.

    A move out of an archived loop stays the `loop_tasks_adopted` pair `_adopt_document_tasks`
    writes and is not also an addition, so only tasks with a null `loop_id` are listed here.
    """
    unowned = []
    if loop.spec_document_id is not None:
        unowned = (
            await session.execute(
                select(Task.id, Task.title)
                .where(
                    Task.project_id == project_id,
                    Task.spec_document_id == loop.spec_document_id,
                    Task.loop_id.is_(None),
                )
                .order_by(Task.id)
            )
        ).all()
    adopted = await _adopt_document_tasks(session, project_id, loop)
    await loop_history.record_tasks_added(
        session,
        project_id,
        loop.id,
        [(row[0], row[1]) for row in unowned],
        by=by,
        source=loop_history.SOURCE_FLOW_BUILT,
    )
    return adopted


async def _batch_loop_summaries(
    session: AsyncSession, job_ids: List[str], *, with_stages: bool = False
) -> Dict[str, LoopSummary]:
    """Compute every job's `loop` block in a fixed set of queries, never a set per job (design D7).

    *with_stages* adds each current task's `stage` and `check_state` (the task list's derivation,
    a fixed ~13 statements more). Off by default: the loops board and the jobs list stay within
    their statement budget and answer as before (`the-app-stays-responsive-while-agents-run`
    FR-6, FR-7); the Loop tab and the Running panel ask for them
    (`task-stages-in-the-build-view-and-dependency-map` FR-11).

    Each loop's block includes its firing decision, and the project-wide facts those decisions read
    are read once for the whole batch (`scheduler.FiringFacts`,
    `the-app-stays-responsive-while-agents-run` D6), so the cost does not grow with the loop count.
    """
    if not job_ids:
        return {}

    loops_result = await session.execute(select(Loop).where(Loop.job_id.in_(job_ids)))
    loops = loops_result.scalars().all()
    if not loops:
        return {}
    loop_by_job = {loop.job_id: loop for loop in loops}

    # B4.2 (design D20): the label the operator recognises a loop by is its job's name — batched
    # here, alongside the other per-loop facts this function already computes, rather than making
    # every caller fetch its own job a second time.
    # `agent` comes along in the same query: the loops index showed a label and a purpose but
    # never said *whose* loop it is, so the operator could not tell who was running what
    # (operator, 2026-08-19: "Looking at the loop page I don't know who owns each loop").
    job_names_result = await session.execute(
        select(AIJob.id, AIJob.name, AIJob.agent).where(AIJob.id.in_(job_ids))
    )
    job_name_by_id: Dict[str, str] = {}
    job_agent_by_id: Dict[str, str] = {}
    for job_id, job_name, job_agent in job_names_result.all():
        job_name_by_id[job_id] = job_name
        job_agent_by_id[job_id] = job_agent

    # Imported inside the function, matching this module's existing convention for
    # `...scheduler` (get_scheduler does the same at three call sites).
    from ...scheduler import (
        DECISION_STALLED,
        FiringFacts,
        _agent_for_next_firing,
        _jobs_with_active_firing,
        _loop_flow_busy_reason,
        decide_firing,
    )

    # `the-app-stays-responsive-while-agents-run` D6: the roster, the provider holds, the running
    # turns, the attendance and each loop's tasks are read once for every loop of the project, and
    # every decision below shares those reads. Safe because `decide_firing` writes nothing.
    facts = FiringFacts(session)
    queue_counts: Dict[str, Dict[str, int]] = {}
    for loop in loops:
        counts = await facts.status_counts(loop)
        if counts:
            queue_counts[loop.id] = counts

    current_tasks_by_loop: Dict[str, List[Dict[str, Any]]] = {}
    # The current-item candidates: each loop's tasks in `CURRENT_ITEM_TASK_STATUSES`, from the one
    # read of the project's open tasks the decisions' walks take their candidates from
    # (`FiringFacts.open_tasks`). In the firing's own `_loop_queue_order`, not restated: the board
    # and the firing must never disagree about which queue item is current, which is exactly what
    # human-only check 13.1 asks. `Task.updated` is scoped to non-pending rows there — see that
    # helper for the bug the scoping fixes.
    #
    # D21: "assigned" is a live status too (`checkpoints.py`'s `_LIVE_TASK_STATUSES`,
    # `task_transitions.py`'s `ENTRY_STATUSES` both already treat it as such) — D3's claim sets
    # exactly this status, so without it a freshly claimed task vanished from `current_task` the
    # moment a firing picked it up.
    #
    # `CURRENT_ITEM_TASK_STATUSES`, not the claimable set: the board answers "what is this loop
    # working on", which includes a `blocked` task (`agent-loops` §85) that a firing must not
    # claim. Sharing one constant for both questions was a live defect — see the constant's own
    # comment for what it looked like.
    candidates = [task for loop in loops for task in await facts.open_tasks(loop)]
    # D10 (`task-dependencies` section 9.10): the firing itself skips a gated candidate rather than
    # claiming it, so "current" has to skip the same one or the board shows a task the next firing
    # will pass over — the exact disagreement human-only check 13.1 exists to catch.
    #
    # `loop-becomes-a-flow` task 1.4: this used to restate the firing's rule inline, with a comment
    # saying it "mirrors" it. It now *calls* it — `scheduler.candidate_is_startable` is the single
    # statement, and only the traversal differs (this one is batched across every loop in six fixed
    # queries, design D7, so it cannot call `_first_startable_candidate` itself).
    #
    # The cap of one is also task 1.4's: a flow may staff several tasks (group 5), and this
    # derivation is already shaped to report them, but group 1 changes no behaviour — so the board
    # still renders exactly one current item.
    #
    # `loop-notices-and-reacts` 4.3/5.5: the board now takes both answers from `decide_firing`
    # rather than re-deriving either. That is why it is one walk per loop and not two — computing
    # the stall label beside a separate candidate walk would have run the dependency gate twice per
    # loop, which is worse than what this replaced. The per-candidate `candidate_is_startable`
    # calls that used to live here are gone; `decide_firing` does that work once.
    stall_reason_by_loop: Dict[str, Optional[str]] = {}
    # What each loop's firing said about who is on what. `FlowStaffing` keeps the firing's two
    # answers — who it *selected* and who it *cannot staff* — as separate named questions, which is
    # what stops a consumer merging them and reading the merge as activity (F26, F63).
    #
    # `loop-becomes-a-flow` group 9, design D15: keyed by task rather than collected as a list,
    # because the walk below asks "is this candidate one the firing would claim, and by whom" per
    # row, and a list would make that a scan. It held one task id per loop and took `selections[0]`
    # until group 5 widened the walk, at which point a flow working three tasks showed one.
    staffing_by_loop: Dict[str, task_attribution.FlowStaffing] = {}
    # **Who is on what, and in what capacity** — answered by `task_attribution`, which is the only
    # module that may read the firing decision's private cannot-staff collection (design D9). This
    # renderer used to derive it inline, and the derivation it replaced is the reason the module
    # exists: F49 shipped with five vitest cases over the rendering and none over the deriving, so
    # a branch that could never match was live from the day it landed.
    #
    # `live_runs`'s answer, from the running turns the decisions below read anyway (D6).
    live_task_ids: frozenset = frozenset()
    for project_id in {loop.project_id for loop in loops}:
        live_task_ids |= await facts.running_task_ids(project_id)
    live = task_attribution.LiveRuns(task_ids=live_task_ids)
    # Task A4.4 (design D13): "is a firing active for this loop" -- the one shared query, now
    # `scheduler._jobs_with_active_firing`, asked *before* the decide loop because the next
    # firing's agent depends on it (`a-flow-is-configured-from-its-own-tab` D2a). `JobRun` has no
    # FK to `Loop`, only `job_id`, so membership in the batch's own `job_ids` is the join.
    firing_active_jobs = await _jobs_with_active_firing(session, job_ids)
    for job_id, loop in loop_by_job.items():
        # Who the *next* firing is for: the staged agent when no firing is active, because the
        # tick applies it before it asks anything (D2a). `LoopSummary.agent` stays the live one.
        job_agent = await _agent_for_next_firing(
            session, loop, job_agent_by_id.get(job_id, ""), job_id in firing_active_jobs
        )
        decision = await decide_firing(session, loop, default_agent=job_agent, facts=facts)
        stall_reason = decision.stall_reason
        if decision.kind == DECISION_STALLED:
            # `stall_reason` is promised to be set exactly when the next firing would be refused,
            # by the computation that would refuse it (`loopCounts.ts`). When the busy guard
            # refuses first, that computation is the guard, and the walk's *"no claimable task"*
            # would be a false account of it: for the length of a hold, or of a turn
            # (`a-spent-allowance-holds-the-queue`, D6). Only a stalled decision is re-asked, so a
            # loop whose agent is working its task keeps reading as running, not stalled.
            stall_reason = (
                await _loop_flow_busy_reason(session, loop, job_agent, facts) or stall_reason
            )
        stall_reason_by_loop[loop.id] = stall_reason
        staffing_by_loop[loop.id] = task_attribution.staffing_from_decision(decision)

    # The current item is the first candidate **in queue order** that is either the task the firing
    # would claim, or a `blocked` one. Order is what makes this `agent-loops` §85 rather than an
    # approximation of it: "in progress or blocked" outranks "oldest pending", and `_loop_queue_order`
    # already puts every non-pending status first. Taking the decision's task directly would invert
    # that for a queue holding both a blocked task and a pending one.
    #
    # No `candidate_is_startable` call here any more: the decision has already answered which task
    # is claimable, so this walk is a lookup rather than a second evaluation of the dependency gate.
    for task in candidates:
        staffing = staffing_by_loop.get(
            task.loop_id, task_attribution.FlowStaffing(selected={}, unstaffable={})
        )
        is_blocked = task.status == "blocked"
        if not is_blocked and staffing.agent_for(task.id) is None:
            continue
        # A blocked task is not claimable and still the loop's current work — the operator is who
        # unblocks it. The firing and the board diverge here on purpose; see
        # `scheduler.CURRENT_ITEM_TASK_STATUSES` for the defect that came of merging the two.
        #
        # **Every match, not the first** (group 9, design D15). The cap of one was task 1.4's, kept
        # while a firing could only ever claim one thing. Order still comes from the query's
        # `_loop_queue_order`, so the card lists them the way the firing considered them.
        entry: Dict[str, Any] = {"id": task.id, "title": task.title, "status": task.status}
        # Who, and what the name means — one answer from one owner. Omitted rather than blank when
        # nobody is on it, so a reader never sees an attribution with no meaning attached.
        attribution = task_attribution.attribute(task, staffing=staffing, live=live)
        if attribution:
            entry["agent"] = attribution.agent
            entry["agent_capacity"] = attribution.capacity
        current_tasks_by_loop.setdefault(task.loop_id, []).append(entry)

    # Each current task's stage and check state, from the task list's own derivation, so the Loop
    # tab and the Running panel word it as the board does
    # (`task-stages-in-the-build-view-and-dependency-map` FR-11).
    if with_stages:
        project_of = {task.id: task.project_id for task in candidates}
        current_ids: Dict[str, List[str]] = {}
        for entries in current_tasks_by_loop.values():
            for entry in entries:
                current_ids.setdefault(project_of[entry["id"]], []).append(entry["id"])
        stage_of: Dict[str, Dict[str, Any]] = {}
        for stage_project_id, ids in current_ids.items():
            stage_of.update(await task_stage_reads(session, stage_project_id, ids))
        for entries in current_tasks_by_loop.values():
            for entry in entries:
                read = stage_of.get(entry["id"], {})
                entry["stage"] = read.get("stage")
                entry["check_state"] = read.get("check_state")

    # Distinct (job_id, conversation_id) pairs first, so a resume-mode job that fired more than
    # once on the same conversation does not join the same question row once per firing.
    conv_subq = (
        select(JobRun.job_id.label("job_id"), JobRun.conversation_id.label("conversation_id"))
        .where(JobRun.job_id.in_(job_ids), JobRun.conversation_id.isnot(None))
        .distinct()
        .subquery()
    )
    open_questions_by_job: Dict[str, int] = {}
    # A count the operator reads as "these still need me", so it must not include a wait nobody is
    # in (`a-task-waits-while-its-run-waits`, design D6). `wait_ended_at` names a question that is
    # unanswered, undeclined, and finished being waited on: the run gave up, said so, and went back
    # to work. Excluded here for the same reason `declined` is — both are settled, differently.
    questions_result = await session.execute(
        select(conv_subq.c.job_id, func.count(Question.id))
        .join(Question, Question.conversation_id == conv_subq.c.conversation_id)
        .where(
            Question.answered.is_(False),
            Question.declined.is_(False),
            Question.wait_ended_at.is_(None),
        )
        .group_by(conv_subq.c.job_id)
    )
    for job_id, count in questions_result.all():
        open_questions_by_job[job_id] = count

    summaries: Dict[str, LoopSummary] = {}
    for job_id, loop in loop_by_job.items():
        summaries[job_id] = LoopSummary(
            id=loop.id,
            label=job_name_by_id.get(job_id, ""),
            agent=job_agent_by_id.get(job_id, ""),
            spec_document_id=loop.spec_document_id,
            purpose=loop.purpose,
            stop_at=loop.stop_at,
            stop_when_queue_empties=loop.stop_when_queue_empties,
            work_needs_evidence=loop.work_needs_evidence,
            stop_reason=loop.stop_reason,
            stopped_at=loop.stopped_at,
            ending_state=loop.ending_state,
            archived_at=loop.archived_at,
            queue=queue_counts.get(loop.id, {}),
            current_tasks=current_tasks_by_loop.get(loop.id, []),
            stall_reason=stall_reason_by_loop.get(loop.id),
            open_questions=open_questions_by_job.get(job_id, 0),
            control=loop.control,
            pending_edit=_pending_loop_edit(loop),
            firing_active=job_id in firing_active_jobs,
        )
    return summaries


async def _loop_continuity_warning(session: AsyncSession, project_id: str) -> Optional[str]:
    """Why this project's loops will have no memory between firings, or None if they will.

    A loop's continuity *is* its checkpoint: `latest_checkpoint_for_loop` is what carries one
    firing's outcome into the next one's briefing (design D5, tasks 7.1-7.3, 9.1). With
    checkpointing off, or with no runner able to generate one, every firing starts blank and the
    briefing simply has no prior-checkpoint section.

    Said at loop creation because that is the moment it can still be acted on. Driving human-only
    check 13.2 on 2026-08-19 took three firings and a database query to notice, and only then
    because the agent said so itself: "no prior checkpoint output was provided to me in this
    firing."

    Advisory, never a refusal — a loop with no memory is a legitimate thing to want; it just
    should not be a surprise.
    """
    from ...checkpoint_policy import resolve_policy

    project = await session.get(Project, project_id)
    if project is None:
        return None
    policy = resolve_policy(None, project)
    if not policy.enabled:
        return (
            "Checkpointing is off for this project, so each firing of this loop will start with "
            "no memory of the last one. Turn it on in project settings to give the loop continuity."
        )
    if not policy.runner_id:
        return (
            "No checkpoint runner is configured for this project, so no checkpoint can be "
            "generated and each firing of this loop will start with no memory of the last one. "
            "Choose one in project settings to give the loop continuity."
        )
    return None


def _pending_loop_edit(loop: Loop) -> Optional[Dict[str, Any]]:
    """Design D11 (task A2.4): report the staged edit separately from the live fields above,
    reading only `pending_edit_at`'s own presence — never inferring "is there a pending edit"
    from the three per-field columns alone, since any one of them staying NULL is a legitimate
    "not touched by this edit", not "there is no edit"."""
    if loop.pending_edit_at is None:
        return None
    pending: Dict[str, Any] = {
        "staged_by": loop.pending_edit_actor,
        "staged_at": loop.pending_edit_at,
    }
    if loop.pending_purpose is not None:
        pending["purpose"] = loop.pending_purpose
    if loop.pending_stop_at is not None:
        pending["stop_at"] = loop.pending_stop_at
    if loop.pending_stop_when_queue_empties is not None:
        pending["stop_when_queue_empties"] = loop.pending_stop_when_queue_empties
    if loop.pending_agent is not None:
        pending["agent"] = loop.pending_agent
    return pending


async def _hand_job_to_scheduler(
    session: AsyncSession, job_id: str, job: Optional[AIJob] = None
) -> None:
    """Register *job* with the running scheduler, or unregister it when `job` is None or disabled.

    **Commits first.** A registered job can fire on the next cron tick, and a firing reads the job
    and its loop back from the database — so the row has to be committed before the scheduler is
    told about it, never after.

    History, because it explains the tests beside this route. The scheduler's job store used to be
    a second, synchronous SQLite engine on this same file, and registering while *this* request
    still held a transaction open failed with `database is locked`, leaving a job `enabled = 1` in
    `ai_jobs` that never fired (`0757be5`). Committing first fixed that case and not its general
    form: any *other* session holding the lock deadlocked the store against the blocked event loop
    in the same way (F351). The store is in memory now (`JobScheduler.start`), so registration
    touches no database at all.

    A failure is logged rather than raised. The row is the source of truth and `start()` reads it,
    so an enabled job that could not be registered now is picked up at the next restart; turning
    the operator's write into a 500 after the job exists would be a worse answer than a late one.
    But it is not *silent*, which is what let the original hide.
    """
    await session.commit()
    try:
        from ...scheduler import get_scheduler

        scheduler = get_scheduler()
        if scheduler is None:
            return  # not initialised yet; `start()` will load this job from the database
        if job is not None and job.enabled:
            registered = await scheduler.add_job(job)
        else:
            registered = await scheduler.remove_job(job_id)
    except Exception:
        logger.exception("could not hand job %s to the scheduler", job_id)
        return
    if not registered and job is not None and job.enabled:
        logger.error(
            "job %s is enabled but the scheduler would not take it; it will not fire until "
            "this Hub restarts",
            job_id,
        )


async def build_flow_rows(
    session: AsyncSession,
    project_id: str,
    body: JobCreate,
    *,
    created_by_run_id: Optional[str],
    by: Dict[str, Any],
    door: str,
) -> Tuple[AIJob, Optional[Loop]]:
    """Add a job and, when the request opts in, its loop, and adopt the document's tasks.

    The half of a create that does not depend on who is asking, shared by `POST /jobs` and by
    approval (`spec.set_phase`, which creates a document's flow as the operator). Request-level
    checks (the agent-job allowance, `initial_tasks`, F265) stay in the route.

    Three rules, each measured (design D6, rounds 2 and 3):

    - **Never commits.** The caller owns the transaction: the route commits once, and approval runs
      this inside a SAVEPOINT that must be able to roll back alone.
    - **Never calls `session.rollback()`.** Inside a SAVEPOINT that discards the whole outer
      transaction, approval included. Raising is enough: the route's session is closed and rolled
      back by `get_session`, and approval's `begin_nested()` rolls back to its savepoint.
    - **The loop is flushed before adoption.** Adoption is an ORM `UPDATE`, which autoflushes the
      pending loop, so an unflushed loop raises its claim `IntegrityError` out of the adoption,
      past the handler that turns it into the 409.

    Raises `HTTPException`, as the helpers it calls do.
    """
    # F54: every refusal is asked before any row is added, so a 4xx leaves nothing behind.
    # Same moment as the cron check below, for the same reason: both are facts about this request
    # that are knowable now, and a job that can only ever fail should not be scheduled (F33).
    await _check_agent_exists(session, project_id, body.agent)

    # Validate cron using croniter
    try:
        from croniter import croniter

        croniter(body.cron)
    except ImportError:
        # croniter not installed - skip validation
        pass
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid cron expression: {e}",
        ) from e

    # F1: valid to croniter is not the same as unambiguous here — see
    # `scheduler.cron_day_ambiguity_reason` for why an expression restricting both day fields
    # fires on a different date than the one this Hub stores and displays. Refused at both write
    # sites so no such expression can reach the scheduler at all.
    day_ambiguity = cron_day_ambiguity_reason(body.cron)
    if day_ambiguity:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=day_ambiguity)

    opts_in = _loop_opts_in(body.purpose, body.stop_at, body.stop_when_queue_empties)
    if opts_in:
        body = body.model_copy(
            update={
                "spec_document_id": await _document_id_for(
                    session, project_id, body.spec_document_id
                )
            }
        )
        await _check_spec_document_conflict(session, project_id, body.spec_document_id)

    job_id = f"job-{short_id()}"
    next_run = None
    try:
        from croniter import croniter

        next_run = croniter(body.cron, datetime.now(timezone.utc)).get_next(datetime)
    except Exception:
        pass

    job = AIJob(
        id=job_id,
        project_id=project_id,
        name=body.name,
        agent=body.agent,
        message=body.message,
        cron=body.cron,
        session_mode=body.session_mode,
        enabled=body.enabled,
        next_run=next_run,
        source=body.source if body.source in ("local", "hub") else "hub",
        created_by_run_id=created_by_run_id,
    )
    session.add(job)
    try:
        await session.flush()
    except IntegrityError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Job with ID '{job_id}' already exists",
        ) from e

    if not opts_in:
        return job, None

    loop = Loop(
        id=f"loop-{short_id()}",
        project_id=project_id,
        job_id=job.id,
        purpose=body.purpose or "",
        stop_at=body.stop_at,
        stop_when_queue_empties=body.stop_when_queue_empties,
        spec_document_id=body.spec_document_id,
        work_needs_evidence=body.work_needs_evidence,
        created_by_run_id=created_by_run_id,
    )
    session.add(loop)
    try:
        # The partial unique index answers a concurrent live claim here, at this flush.
        await session.flush()
    except IntegrityError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"document '{body.spec_document_id}' is already claimed by another loop",
        ) from e
    # The creation entry rides this transaction (`a-loops-history-records-its-creation-and-queue-
    # additions` D4): a refusal after this point rolls the loop back and the entry with it.
    await loop_history.record_created(session, project_id, loop, by=by, door=door, agent=job.agent)
    # A flow and the queue it just adopted land together — a loop that exists while its tasks
    # still read `loop_id = NULL` is the F28 state itself.
    await _adopt_and_record(session, project_id, loop, by)
    return job, loop


@router.post("", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
async def create_job(
    body: JobCreate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
    agent_identity: Optional[str] = Header(default=None, alias="X-AgentWeave-Agent"),
    run_identity: Optional[str] = Header(default=None, alias="X-AgentWeave-Run"),
):
    """Create a new AI job."""
    project_id, _ = project
    await _require_agent_job_allowance(session, project_id, agent_identity, run_identity)

    # Design D4: a loop's continuity is by checkpoint, not by resumed session. Checked before the
    # job row is created — an error response must not leave a half-created job behind.
    if body.session_mode == "resume" and _loop_opts_in(
        body.purpose, body.stop_at, body.stop_when_queue_empties
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="this job is a loop; continuity is by checkpoint, not by resumed session",
        )

    # Design D4: `work_needs_evidence` and `spec_document_id` are loop fields that do not opt a job
    # in, and a loop field on a job that is not becoming a loop is refused rather than dropped
    # (F157: PATCH already refused the document; a create used to answer 201 and forget it).
    #
    # Before the job row, like every other check in this block, so a 400 leaves nothing behind.
    if body.spec_document_id is not None and not _loop_opts_in(
        body.purpose, body.stop_at, body.stop_when_queue_empties
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "spec_document_id describes a loop; give this job a purpose or a stop "
                "condition to make it one"
            ),
        )
    if body.work_needs_evidence is not None and not _loop_opts_in(
        body.purpose, body.stop_at, body.stop_when_queue_empties
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "work_needs_evidence describes a loop; give this job a purpose or a stop "
                "condition to make it one"
            ),
        )

    # F543: the rules `create_loop` and `create_flow` applied in the MCP adapter alone, so the
    # same body posted to `/agent-actions/jobs` got none of them. Both before any row exists.
    #
    # A flow's requirements are its evidence chain, so the declaration is refused beside a
    # document for every caller. A stop condition is required of an *agent* creating a loop (the
    # operator may leave one off: a loop's spec allows none), because an agent's loop that cannot
    # stop is one nobody is watching. The third adapter rule, a document making the call a flow,
    # needs nothing here: a document on this route already makes it one.
    if body.spec_document_id is not None and body.work_needs_evidence is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "a flow's work is always governed by evidence: its document's requirements are the "
                "chain, and approving one of its tasks merges the commit a reviewer accepted. Only "
                "a loop with no document declares work_needs_evidence; leave spec_document_id off "
                "(create_loop) if that is what you want"
            ),
        )
    if (
        agent_identity
        and run_identity
        and _loop_opts_in(body.purpose, body.stop_at, body.stop_when_queue_empties)
        and body.stop_at is None
        and not body.stop_when_queue_empties
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "a loop needs a stop condition: supply stop_at or stop_when_queue_empties=True. "
                "Nothing was created"
            ),
        )

    # Design D2's "definition window": `initial_tasks` is validated up front, before any row is
    # created, so one malformed entry cannot leave a job (and its loop) half-created behind a 422.
    initial_task_bodies: List[TaskCreate] = []
    for index, item in enumerate(body.initial_tasks or []):
        try:
            initial_task_bodies.append(TaskCreate(**item))
        except ValidationError as e:
            raise HTTPException(
                status_code=422,
                detail=f"invalid initial_tasks[{index}] entry: {e}\nNothing was created.",
            ) from e

    # F265: the seeding below goes through `_authorize_loop_task_creation`, which admits the
    # operator and the agent the loop triggers (D8) and nobody else. An agent creating a loop for
    # another agent was refused there, after the job and loop had been committed and left enabled
    # with a queue that could never drain. The same rule, asked here, before any row exists.
    seeding_agent = agent_identity if agent_identity and run_identity else None
    if (
        initial_task_bodies
        and seeding_agent is not None
        and seeding_agent != body.agent
        and _loop_opts_in(body.purpose, body.stop_at, body.stop_when_queue_empties)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"initial_tasks can seed only a loop that runs you: this one runs "
                f"'{body.agent}', and only '{body.agent}' or the operator may add to its queue. "
                "Nothing was created. Create the loop without initial_tasks, then send_message "
                f"'{body.agent}' the tasks to add, or ask_user the operator to add them."
            ),
        )

    if _loop_opts_in(body.purpose, body.stop_at, body.stop_when_queue_empties):
        # F414: the tasks are created one commit at a time after the job and loop, so a refusal of
        # the second (an unknown requirement, an id already taken) used to leave an enabled loop
        # holding the first. Every refusal a task create makes from its body is asked here instead.
        await _check_initial_tasks(session, project_id, initial_task_bodies)

    # F1083: a document whose build is running already has its driver. Asked here and not in
    # `build_flow_rows`, which the build itself uses to create its own flow. Before any row exists,
    # so no job, loop or task changes on a refusal.
    if body.spec_document_id is not None:
        running = await builds_service.running_build(
            session, await _document_id_for(session, project_id, body.spec_document_id)
        )
        # A build whose own flow was archived has no driver left, so it no longer counts.
        driver_loop = (
            await session.get(Loop, running.loop_id)
            if running is not None and running.loop_id
            else None
        )
        if driver_loop is not None and driver_loop.archived_at is not None:
            running = None
        if running is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"document '{running.document_id}' is already being built by build "
                    f"'{running.id}', driven by {running.driver}; a flow or loop cannot be "
                    "added to a running build. Nothing was created"
                ),
            )

    # The agent, the cron expression and the document claim are asked by `build_flow_rows`, which
    # approval (`set_phase`) shares, so both doors refuse the same things with the same answers.
    by = loop_history.by_headers(agent_identity, run_identity)
    job, loop = await build_flow_rows(
        session,
        project_id,
        body,
        created_by_run_id=run_identity,
        by=by,
        door=loop_history.DOOR_JOBS,
    )
    # One commit for the job, its loop and the tasks the loop adopted. The job used to be committed
    # first, so a loop insert refused afterwards left an enabled job with no loop (F54's shape).
    await session.commit()
    await session.refresh(job)
    job_id = job.id

    # Loop opt-in (design D6): a `Loop` row is created iff at least one of the three fields was
    # supplied non-default.
    loop_summary: Optional[LoopSummary] = None
    if loop is not None:
        # Seeds the new loop's queue in the same call that creates it (design D2's "definition
        # window"). `create_task_for_actor` is the single `Task(` construction site — reused here
        # rather than duplicated. Its refusals are asked before the first commit wherever they can
        # be: the F265 check above refuses every creator the loop-authorship gate
        # (`_authorize_loop_task_creation`) would, and `job.run_count` is always 0 for a job this
        # call just created; the entry status is `TaskCreate`'s own validator; and
        # `_check_initial_tasks` asked the body-only rest (F414). What remains is a race between
        # those checks and this commit: a task id taken meanwhile, or the calling agent archived
        # mid-call (which the gate also refuses, and which `agent_archivable` makes unlikely while
        # its run is live).
        actor = (
            run_actor(run_identity, agent_identity)
            if agent_identity and run_identity
            else operator()
        )
        seeded = []
        for task_body in initial_task_bodies:
            task_body.loop_id = loop.id
            created_task = await create_task_for_actor(
                task_body,
                project_id=project_id,
                assigner=agent_identity,
                created_by_run_id=run_identity,
                actor=actor,
                session=session,
                record_addition=False,
            )
            seeded.append((created_task.id, created_task.title))
        # One entry for the seeding call, not one per task (D1). The tasks were committed one at a
        # time above (F414 already refuses what it can before the first), so the entry follows them.
        await loop_history.record_tasks_added(
            session,
            project_id,
            loop.id,
            seeded,
            by=by,
            source=loop_history.SOURCE_INITIAL_TASKS,
        )
        await session.commit()

        # Computed, never hand-assembled — and computed *after* `initial_tasks`, which is the
        # whole point. This response used to carry a literal `queue={}, current_tasks=[]`, built
        # before the seeding loop below it had run, so the one call that puts tasks into a loop's
        # queue replied that the queue was empty. `_batch_loop_summaries` is what every other
        # route answers this question with; a second implementation is what drifted.
        loop_summary = (await _batch_loop_summaries(session, [job.id])).get(job.id)

    await _hand_job_to_scheduler(session, job_id, job)

    await sse_manager.broadcast(project_id, "job_created", {"id": job_id, "name": body.name})
    await persist_event(
        session,
        project_id,
        "job_created",
        {"id": job_id, "name": body.name, "agent": body.agent},
        agent=body.agent,
    )

    job.loop = loop_summary
    if loop_summary is not None:
        job.continuity_warning = await _loop_continuity_warning(session, project_id)
    return job


@router.get("", response_model=List[JobResponse])
async def list_jobs(
    agent: Optional[str] = Query(None),
    include_archived: bool = Query(False),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """List jobs, optionally filtered by agent. Archived jobs (design D16) are excluded unless
    `include_archived=true` (B2.4) — nothing is deleted, so a caller that wants them can always
    ask."""
    project_id, _ = project
    q = select(AIJob).where(AIJob.project_id == project_id)
    if agent:
        q = q.where(AIJob.agent == agent)
    if not include_archived:
        q = q.where(AIJob.archived_at.is_(None))
    q = q.order_by(AIJob.created_at)
    result = await session.execute(q)
    jobs = result.scalars().all()
    loop_summaries = await _batch_loop_summaries(session, [job.id for job in jobs])
    for job in jobs:
        job.loop = loop_summaries.get(job.id)
    return jobs


@router.get("/{job_id}", response_model=JobResponse)
async def get_job(
    job_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Get job details with last 10 run history entries."""
    project_id, _ = project
    job = await session.get(AIJob, job_id)
    if job is None or job.project_id != project_id:
        raise HTTPException(status_code=404, detail="Job not found")

    # Load last 10 runs
    q = select(JobRun).where(JobRun.job_id == job_id).order_by(JobRun.fired_at.desc()).limit(10)
    result = await session.execute(q)
    runs = result.scalars().all()

    # `loop`: reuses the same batch functions as `list_jobs` with a one-element id list (design
    # D7) — no separate single-job code path to keep in sync with the batch one.
    loop_summaries = await _batch_loop_summaries(session, [job_id])

    # Convert to dict and add history
    job_dict = {
        "id": job.id,
        "project_id": job.project_id,
        "name": job.name,
        "agent": job.agent,
        "message": job.message,
        "cron": job.cron,
        "session_mode": job.session_mode,
        "enabled": job.enabled,
        "created_at": job.created_at,
        "last_run": job.last_run,
        "next_run": job.next_run,
        "run_count": job.run_count,
        "last_session_id": job.last_session_id,
        "source": job.source,
        "archived_at": job.archived_at,
        "loop": loop_summaries.get(job_id),
        # The model `GET /jobs/{id}/history` answers with, not a hand-built copy: the copy carried
        # six keys and dropped `error_summary` and `tick_count`, the two a failure is read by (F226).
        "history": await _firing_responses(session, runs),
    }

    return job_dict


def _archived_job_detail(job: AIJob) -> Dict[str, Any]:
    archived_at = job.archived_at.isoformat() if job.archived_at else None
    return {
        "message": (
            f"This job was archived at {archived_at} and cannot run again: archiving retires it, "
            "and there is no unarchive. Create a new job with the work instead."
        ),
        "code": "job_archived",
        "job_id": job.id,
        "archived_at": archived_at,
    }


@router.patch("/{job_id}", response_model=JobResponse)
async def update_job(
    job_id: str,
    body: JobUpdate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
    agent_identity: Optional[str] = Header(default=None, alias="X-AgentWeave-Agent"),
    run_identity: Optional[str] = Header(default=None, alias="X-AgentWeave-Run"),
):
    """Update job fields (enabled, name, message, cron, session_mode).

    Validated, written, committed, then followed up, each step its own function so a settings
    proposal's Apply runs the same ones (`agents-propose-settings-changes-the-operator-edits-and-
    applies`, D3)."""
    project_id, _ = project
    await _require_agent_job_allowance(session, project_id, agent_identity, run_identity)
    job = await session.get(AIJob, job_id)
    if job is None or job.project_id != project_id:
        raise HTTPException(status_code=404, detail="Job not found")
    await validate_job_update(session, project_id, job, body)
    update_scheduler = await write_job_update(
        session, project_id, job, body, agent_identity, run_identity
    )
    await session.commit()
    await session.refresh(job)
    await after_job_update_commit(session, job, update_scheduler)

    loop_summaries = await _batch_loop_summaries(session, [job_id])
    job.loop = loop_summaries.get(job_id)
    return job


async def validate_job_update(
    session: AsyncSession, project_id: str, job: AIJob, body: JobUpdate
) -> None:
    """The refusals judged before anything is staged: an archived or ended job switched on, a
    missing agent, `work_needs_evidence`. The rest (a loop field on a plain job, a cron expression,
    resume on a loop) are judged as `write_job_update` stages them, against the loop state the
    earlier fields leave; nothing is committed before either."""
    job_id = job.id
    # F222: archiving is the one way to retire a job, and it hides the job (and its loop) from the
    # default listings. Re-enabling one used to be accepted, which registered it with the scheduler
    # while it stayed hidden: an archived loop claimed a task and spent a turn on it, the exact
    # governance failure D17 names. There is no unarchive, so the remedy is a new job.
    if body.enabled is True and job.archived_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_archived_job_detail(job))

    # F13: re-enabling a loop that has already ended used to be accepted, and then silently
    # undone — the job fired once more a minute later, hit `_loop_stop_reason` again, and set
    # `enabled` back to false, leaving `enabled: true` alongside `stopped_at` and
    # `ending_state` in between. Refused here, before anything is mutated, so the operator is
    # told the toggle cannot do what it looks like it does. `ending_state` is the definitive
    # ended signal (`Loop.ending_state`); a loop merely paused with `toggle_job` leaves it
    # `None` and re-enabling that is still ordinary and still allowed. The remedy named is a
    # new loop rather than "give this one work", because D12 closes an ended loop's queue to
    # every caller, the operator included (see `_authorize_loop_task_creation` in tasks.py) —
    # there is no way to feed this one.
    # F925: create checks the roster and so must the switch-on; an agent a sync removed or the
    # operator archived leaves its jobs behind, and enabling one only schedules refused firings.
    if body.enabled is True and not job.enabled and body.agent is None:
        await _check_agent_exists(session, project_id, job.agent)

    if body.enabled is True and not job.enabled:
        ended_result = await session.execute(select(Loop).where(Loop.job_id == job_id))
        ended_loop = ended_result.scalar_one_or_none()
        if ended_loop is not None and ended_loop.ending_state is not None:
            ended_reason = ended_loop.stop_reason or ended_loop.ending_state
            ended_when = (
                ended_loop.stopped_at.isoformat() if ended_loop.stopped_at else "an unknown time"
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": (
                        f"This loop has ended ({ended_reason}) at {ended_when} and cannot be "
                        "restarted: its queue is closed, so the next firing would stop it again "
                        "within the minute. Create a new loop with the work instead."
                    ),
                    "code": "loop_ended",
                    "loop_id": ended_loop.id,
                    "ending_state": ended_loop.ending_state,
                    "stop_reason": ended_loop.stop_reason,
                    "stopped_at": (
                        ended_loop.stopped_at.isoformat() if ended_loop.stopped_at else None
                    ),
                },
            )

    # Loop fields (design D6): supplying any of the five on a job with no `Loop` row is a 400
    # unless this update is the one that opts the job in for the first time (mirrors create_job's
    # "at least one field" rule). `spec_document_id` alone does NOT opt a job in (design D2 keeps
    # that stricter contract on the agent-facing `create_loop` tool only) — it is still gated on an
    # existing loop or one of the other three fields alongside it, same as `stop_reason`.

    # `work_needs_evidence` is not one of those five: it is refused outright, always, whether or not
    # this job is a loop already (design D3 — declared at creation, refused on edit). It is also not
    # staged like the three definition fields below, and the difference is what the pending-edit
    # machinery is *for*: it defers an edit to a **firing** boundary, and this field is never read
    # by a firing — it is read at approval, per task. Staging it would apply a decision about the
    # operator's main branch at a moment the scheduler's clock chose; accepting it on the spot is
    # worse still, changing what approval writes half way through a queue.
    if body.work_needs_evidence is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "a loop declares at creation whether its work needs evidence, and it cannot be "
                "changed afterwards — create a loop with the declaration you want, and offer this "
                "loop's tasks to it"
            ),
        )


async def write_job_update(
    session: AsyncSession,
    project_id: str,
    job: AIJob,
    body: JobUpdate,
    agent_identity: Optional[str],
    run_identity: Optional[str],
) -> bool:
    """Stage *body* onto *job* and its loop, with its event rows and deferred frames, without
    committing. A refusal raises `HTTPException` with nothing committed. Answers whether the
    scheduler must be told after the commit."""
    job_id = job.id
    loop_ended = False
    # `a-flow-is-configured-from-its-own-tab` D2. The default agent is operator-only: this body is
    # also the agent plane's `PATCH /agent-actions/jobs/{id}`, and a run that could re-point a loop
    # at itself would, under `control="creator"`, decide what enters its queue. Checked before
    # anything is mutated, so a refusal leaves nothing half-applied. `agent` is not a loop field and
    # never opts a plain job into being one, so the loop is looked up for it on its own, before the
    # loop-fields branch below can create one.
    agent_loop: Optional[Loop] = None
    if body.agent is not None:
        if agent_identity or run_identity:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="only the operator can change which agent a job names",
            )
        await _check_agent_exists(session, project_id, body.agent)
        agent_loop = (
            await session.execute(select(Loop).where(Loop.job_id == job_id))
        ).scalar_one_or_none()

    loop_fields_supplied = (
        body.purpose is not None
        or body.stop_at is not None
        or body.stop_when_queue_empties is not None
        or body.stop_reason is not None
        or body.spec_document_id is not None
    )
    staged_edit_event: Optional[Dict[str, Any]] = None
    loop_stopped_event: Optional[Dict[str, Any]] = None
    if loop_fields_supplied:
        loop_result = await session.execute(select(Loop).where(Loop.job_id == job_id))
        loop = loop_result.scalar_one_or_none()
        loop_already_existed = loop is not None
        if body.stop_reason is not None and loop is not None and loop.ending_state is not None:
            # An ending is written once (design D2a): a second stop would only reword how, why or
            # when this loop ended. Refused before anything is mutated, so nothing half-applies.
            ended_when = loop.stopped_at.isoformat() if loop.stopped_at else "an unknown time"
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": (
                        f"this loop already ended ({loop.stop_reason or loop.ending_state}) at "
                        f"{ended_when}; its record is left as it was"
                    ),
                    "code": "loop_already_ended",
                    "loop_id": loop.id,
                    "ending_state": loop.ending_state,
                    "stop_reason": loop.stop_reason,
                    "stopped_at": loop.stopped_at.isoformat() if loop.stopped_at else None,
                },
            )
        if loop is None:
            if not _loop_opts_in(body.purpose, body.stop_at, body.stop_when_queue_empties):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "this job is not a loop; create it with a purpose or stop condition "
                        "to make it one"
                    ),
                )
            loop = Loop(
                id=f"loop-{short_id()}",
                project_id=project_id,
                job_id=job_id,
                purpose="",
            )
            session.add(loop)
        if body.spec_document_id is not None:
            document_id = await _document_id_for(session, project_id, body.spec_document_id)
            await _check_spec_document_conflict(
                session, project_id, document_id, exclude_loop_id=loop.id
            )
            loop.spec_document_id = document_id
            # A claim made by editing an existing loop reaches the same F28 state as one made at
            # creation, so it adopts on the same terms. Unlike the definition edits below this is
            # applied on the spot rather than staged: the document binding is not part of the
            # definition a firing under way was briefed with, and leaving the queue empty until the
            # next firing would preserve exactly the bug.
            await _adopt_and_record(
                session, project_id, loop, loop_history.by_headers(agent_identity, run_identity)
            )

        # Design D11 (task A2.1/A2.2): once a loop already exists, purpose/stop_at/
        # stop_when_queue_empties are its *definition*, and an edit to it is always accepted but
        # never applied on the spot — it is staged here and applied at the loop's next firing,
        # before that firing's briefing is composed (`scheduler._stage_pending_loop_edit`), so a
        # firing already under way keeps the definition it was briefed with. A loop being opted
        # into existence by THIS call has no firing history to protect, so it is written directly,
        # exactly as loop creation always has been.
        definition_edit_supplied = (
            body.purpose is not None
            or body.stop_at is not None
            or body.stop_when_queue_empties is not None
        )
        if definition_edit_supplied and loop_already_existed:
            changes: Dict[str, Any] = {}
            if body.purpose is not None:
                changes["purpose"] = body.purpose
                loop.pending_purpose = body.purpose
            if body.stop_at is not None:
                changes["stop_at"] = body.stop_at.isoformat()
                loop.pending_stop_at = body.stop_at
            if body.stop_when_queue_empties is not None:
                changes["stop_when_queue_empties"] = body.stop_when_queue_empties
                loop.pending_stop_when_queue_empties = body.stop_when_queue_empties
            actor = agent_identity or "operator"
            loop.pending_edit_actor = actor
            loop.pending_edit_at = datetime.now(timezone.utc)
            staged_edit_event = {
                "id": loop.id,
                "actor": actor,
                "changes": changes,
            }
        else:
            if body.purpose is not None:
                loop.purpose = body.purpose
            if body.stop_at is not None:
                loop.stop_at = body.stop_at
            if body.stop_when_queue_empties is not None:
                loop.stop_when_queue_empties = body.stop_when_queue_empties

        if body.stop_reason is not None:
            # B2.5/D17: an operator stating why this loop stopped is itself "an operator stop" —
            # the one ending path `scheduler.py`'s own stop-condition check cannot see, since it
            # never fires from there. So it must end the loop the same way a firing does, through
            # the same function: this route used to write `stop_reason` and `ending_state` and
            # nothing else, leaving `stopped_at` NULL and the job *enabled*. A loop stopped by the
            # operator went on firing once a minute while every reader reported it stopped.
            end_loop(
                job,
                loop,
                reason=body.stop_reason,
                when=datetime.now(timezone.utc),
                completed=False,
            )
            loop_ended = True
            # The refusal above guarantees this loop was running, so this call did end it. The
            # row joins the transaction: if it cannot be written, the stop is not either.
            loop_stopped_event = {
                "job_id": job.id,
                "loop_id": loop.id,
                "reason": body.stop_reason,
            }
            await persist_event(
                session,
                project_id,
                "loop_stopped",
                loop_stopped_event,
                agent=agent_identity,
                loop_id=loop.id,
                commit=False,
            )
        loop.updated_by_run_id = run_identity

    if body.agent is not None:
        if agent_loop is not None:
            # A loop that already existed: the agent joins the staged definition, applied at the
            # next firing (D2). One PATCH makes one `loop_edit_staged`, carrying every field.
            agent_loop.pending_agent = body.agent
            if staged_edit_event is None:
                agent_loop.pending_edit_actor = "operator"
                agent_loop.pending_edit_at = datetime.now(timezone.utc)
                agent_loop.updated_by_run_id = run_identity
                staged_edit_event = {"id": agent_loop.id, "actor": "operator", "changes": {}}
            staged_edit_event["changes"]["agent"] = body.agent
        else:
            # A plain job, or a loop this same call just created: nothing to protect, so it is
            # applied on the spot. A resume-mode job must not hand the old agent's provider session
            # to the new one.
            if job.agent != body.agent:
                job.last_session_id = None
            job.agent = body.agent

    # Design D4: a loop's continuity is by checkpoint, not by resumed session. Checked before
    # job.session_mode is mutated below, against the job's loop status AFTER this request is
    # applied — either the loop just resolved/created above, or (when no loop fields were
    # supplied in this request) whatever Loop row the job already had.
    if body.session_mode == "resume":
        job_is_loop = loop_fields_supplied and loop is not None
        if not job_is_loop:
            existing_loop_result = await session.execute(select(Loop).where(Loop.job_id == job_id))
            job_is_loop = existing_loop_result.scalar_one_or_none() is not None
        if job_is_loop:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="this job is a loop; continuity is by checkpoint, not by resumed session",
            )

    # Track if we need to update scheduler. An ending is one of the reasons: `end_loop` clears
    # `job.enabled`, and a job left registered would keep firing whatever the row says.
    update_scheduler = loop_ended

    if body.name is not None:
        job.name = body.name
    if body.message is not None:
        job.message = body.message
    if body.cron is not None:
        # F1, checked before croniter is even reached, so the rule does not quietly lapse on an
        # installation without it — the `else` branch below still stores the expression.
        day_ambiguity = cron_day_ambiguity_reason(body.cron)
        if day_ambiguity:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=day_ambiguity)

        # Validate cron
        croniter_available = True
        try:
            from croniter import croniter
        except ImportError:
            croniter_available = False

        if croniter_available:
            try:
                croniter(body.cron)
            except Exception as e:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid cron expression: {e}",
                ) from e

            job.cron = body.cron
            # Recompute next_run
            try:
                itr = croniter(body.cron, datetime.now(timezone.utc))
                job.next_run = itr.get_next(datetime)
            except Exception:
                job.next_run = None
        else:
            job.cron = body.cron
            job.next_run = None
        update_scheduler = True

    if body.session_mode is not None:
        job.session_mode = body.session_mode
    if body.enabled is not None:
        job.enabled = body.enabled
        update_scheduler = True

    job.updated_by_run_id = run_identity

    # Every event row is staged here, above the commit, and each frame is deferred to it, in this
    # order (design D3): a reader reacting to a frame can already see the row it reports.
    if staged_edit_event is not None:
        # Task A2.5: recorded with actor and time — mirrors `loop_control_changed`'s own pair (A1).
        await persist_event(
            session,
            project_id,
            "loop_edit_staged",
            staged_edit_event,
            agent=None if staged_edit_event["actor"] == "operator" else staged_edit_event["actor"],
            loop_id=staged_edit_event["id"],
            commit=False,
        )
        defer_broadcast(session, project_id, "loop_edit_staged", staged_edit_event)
    if loop_stopped_event is not None:
        defer_broadcast(session, project_id, "loop_stopped", loop_stopped_event)
    defer_broadcast(session, project_id, "job_updated", {"id": job_id, "enabled": job.enabled})
    return update_scheduler


async def after_job_update_commit(
    session: AsyncSession, job: AIJob, update_scheduler: bool
) -> None:
    """Hand the committed job to the scheduler, where its schedule or switch changed."""
    job_id = job.id

    # Update scheduler. `update_job` is remove-then-add, so handing it the job it should now be
    # running under is the same statement as registering one for the first time.
    if update_scheduler:
        await _hand_job_to_scheduler(session, job_id, job if job.enabled else None)


@router.delete("/{job_id}")
async def delete_job(
    job_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
    agent_identity: Optional[str] = Header(default=None, alias="X-AgentWeave-Agent"),
    run_identity: Optional[str] = Header(default=None, alias="X-AgentWeave-Run"),
):
    """Refuse outright (design D16, B2.1). Nothing is deletable — a job archives instead.

    A caller that asked to destroy data is told plainly that it did not happen, rather than
    having the request silently reinterpreted as an archive: that would leave a caller who
    genuinely meant "gone forever" believing something happened that did not.
    """
    del agent_identity, run_identity  # signature parity with the other job routes only
    project_id, _ = project
    job = await session.get(AIJob, job_id)
    if job is None or job.project_id != project_id:
        raise HTTPException(status_code=404, detail="Job not found")
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="jobs are archived, not deleted — archive this job instead; nothing was removed",
    )


@router.post("/{job_id}/archive", response_model=JobResponse)
async def archive_job(
    job_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
    agent_identity: Optional[str] = Header(default=None, alias="X-AgentWeave-Agent"),
    run_identity: Optional[str] = Header(default=None, alias="X-AgentWeave-Run"),
):
    """Archive a job (design D16/D18). Hides it from default listings; deletes nothing.

    Two gates for an agent caller, and they are different questions. `_require_agent_job_allowance`
    asks whether this run may manage scheduled work at all — the standing `allow_agent_jobs` project
    setting. `require_operator_direction` asks whether the operator has directed *this* archive, of
    *this* job, now; D18's rule that the answer is required whatever the run's permission posture is,
    and that the standing allowance is not a standing yes.

    **That second gate moved here on 2026-09-09**
    (`2026-09-07-an-agent-without-mcp-is-not-told-it-has-nothing`, §3.1). It used to live in the MCP
    tool alone, so this route asked nothing and an agent reaching the same effect over HTTP was
    governed by the allowance and nothing else. The rule is the contract's now, and
    `mcp_server.archive_job` no longer holds a copy — two independent confirmations for one archive
    would be a worse product than none.

    **The order of the two is deliberate.** The direction gate runs *after* the job is known to
    exist, to be unarchived, and to have no loop, so a card is only ever put in front of the operator
    for an archive that would otherwise have happened. Asking a person to authorise a 404 is asking
    them to read something that means nothing.

    B3.3: a job with a `Loop` is refused here, for an agent caller only. D18's own text is
    explicit that "archive_job's agent path therefore only ever targets a job with no loop" —
    an agent cannot reach `POST /loops/{id}/archive` at all (no agent credential authenticates
    against it), so without this check an agent could archive the *job* a running loop owns and
    hide that loop from the default listing while it keeps firing. `agent_identity`/`run_identity`
    both absent is how `_require_agent_job_allowance` itself recognises an operator call (it
    returns immediately in that case, a few lines above) — mirrored here rather than restated
    differently, so the two checks agree on what "an agent is calling" means. The operator's own
    path through this same route is intentionally NOT restricted this way and does not require the
    loop to have ended first either (that rule, B2.3, is specific to archiving the *loop* itself).

    **Decided by the operator, 2026-09-23: it stays that way.** Refusing a running loop here was
    offered and declined, because the app has no control that stops a loop (F225, D6), so the
    refusal would strand the operator exactly as `agent-loops`' "Archiving a job retires its loop"
    scenario records happening on 2026-08-21. The job's archive ends the loop instead (F224, below).
    Revisited when `LoopTab` gained Stop: it stays, because the archive already ends the loop and
    disables the job in one transaction (nothing is left firing), and the main spec says the
    operator need not stop it first.
    """
    project_id, _ = project
    await _require_agent_job_allowance(session, project_id, agent_identity, run_identity)
    job = await session.get(AIJob, job_id)
    if job is None or job.project_id != project_id:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.archived_at is not None:
        raise HTTPException(status_code=400, detail="job is already archived")
    loop_result = await session.execute(select(Loop).where(Loop.job_id == job_id))
    loop = loop_result.scalar_one_or_none()
    if (agent_identity is not None or run_identity is not None) and loop is not None:
        raise HTTPException(
            status_code=400,
            detail="this job has a loop; loops are archived by the operator only",
        )

    if agent_identity is not None or run_identity is not None:
        # `_require_agent_job_allowance` above has already refused an agent caller whose attribution
        # is incomplete, so `agent_identity` is a string by the time this runs. The `tool_use_id` is
        # the one the MCP tool has always used, so the operator's card is the same card, joinable by
        # `_operator_already_refused` exactly as before.
        await require_operator_direction(
            session,
            project_id=project_id,
            agent=str(agent_identity),
            run_id=run_identity,
            tool_name="archive_job",
            tool_use_id=f"archive-{job_id}",
            # F861: the operator decides on *which* job, and the card can only show what is here.
            tool_input={"job_id": job_id, "job_name": job.name, "cron": job.cron},
            action="archiving this job",
        )

    archived_at = datetime.now(timezone.utc)
    job.archived_at = archived_at
    job.enabled = False
    job.updated_by_run_id = run_identity
    ended_now = False
    if loop is not None:
        # F224: an archived job cannot be switched back on (F222), so a loop archived with it
        # has stopped for good — and must say so. Its record used to keep `ending_state` NULL,
        # read as "still running" forever, with no route left that could give it an ending.
        ended_now = end_loop(
            job, loop, reason=ARCHIVED_WITH_JOB_REASON, when=archived_at, completed=False
        )
        loop.archived_at = archived_at
    # A firing whose message was withdrawn before this fix stays `in_progress` with nothing left
    # to finish it (F625); the archive is the last write this job gets, so it closes them.
    from ...scheduler import close_firings_left_without_input

    await close_firings_left_without_input(session, project_id, job_id)

    # Rows and deferred frames above the one commit, in this order (design D3a): the loop's own
    # history records the stop and the archival, and an open loop tab is told.
    await persist_event(
        session, project_id, "job_archived", {"id": job_id}, agent=agent_identity, commit=False
    )
    defer_broadcast(session, project_id, "job_archived", {"id": job_id})
    if loop is not None:
        if ended_now:
            stopped_payload = {
                "job_id": job_id,
                "loop_id": loop.id,
                "reason": ARCHIVED_WITH_JOB_REASON,
            }
            await persist_event(
                session,
                project_id,
                "loop_stopped",
                stopped_payload,
                agent=agent_identity,
                loop_id=loop.id,
                commit=False,
            )
            defer_broadcast(session, project_id, "loop_stopped", stopped_payload)
        await persist_event(
            session,
            project_id,
            "loop_archived",
            {"id": loop.id},
            agent=agent_identity,
            loop_id=loop.id,
            commit=False,
        )
        defer_broadcast(session, project_id, "loop_archived", {"id": loop.id})

    await session.commit()
    await session.refresh(job)

    await _hand_job_to_scheduler(session, job_id)

    loop_summaries = await _batch_loop_summaries(session, [job_id])
    job.loop = loop_summaries.get(job_id)
    return job


async def _firing_responses(session: AsyncSession, runs: List[JobRun]) -> List[JobRunResponse]:
    """The firings as the history answers them, each with the run it started (None if none)."""
    run_ids = await run_ids_for_firings(session, runs)
    responses = [JobRunResponse.model_validate(run) for run in runs]
    for response in responses:
        response.run_id = run_ids.get(response.id)
    return responses


@router.get("/{job_id}/history", response_model=List[JobRunResponse])
async def get_job_history(
    job_id: str,
    limit: int = Query(100, ge=1, le=1000),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Get job run history."""
    project_id, _ = project
    job = await session.get(AIJob, job_id)
    if job is None or job.project_id != project_id:
        raise HTTPException(status_code=404, detail="Job not found")

    q = select(JobRun).where(JobRun.job_id == job_id).order_by(JobRun.fired_at.desc()).limit(limit)
    result = await session.execute(q)
    return await _firing_responses(session, result.scalars().all())


async def _loop_in_flight_decision(session: AsyncSession, job: AIJob) -> Optional[FiringDecision]:
    """The decision, when this job's loop declined to fire because everything it could take is
    already staffed — finding F48's question, asked of the decision rather than guessed from a row.

    Re-deciding is cheap and, more to the point, it is the only honest way to ask. The firing that
    just declined recorded nothing at all (design: F23), so there is no artefact to read; the
    alternative would be inferring health from the *absence* of a row, which is exactly how "the
    flow is fine" and "the flow broke" became indistinguishable in the first place.

    `None` for a plain job with no loop, which is right: `DECISION_IN_FLIGHT` is a loop's outcome,
    so a plain job that failed to fire really did fail.
    """
    from ...scheduler import DECISION_IN_FLIGHT, decide_firing

    loop = (await session.execute(select(Loop).where(Loop.job_id == job.id))).scalar_one_or_none()
    if loop is None:
        return None
    decision = await decide_firing(session, loop, default_agent=job.agent or "")
    return decision if decision.kind == DECISION_IN_FLIGHT else None


async def _held_in_flight_reasons(
    session: AsyncSession, project_id: str, decision: FiringDecision
) -> List[str]:
    """Each held agent the in-flight tasks are staffed to, in its hold's short form (design D11).

    A held agent's task is staffed and its input queued, but nobody is working it, so *"already
    being worked"* would be false for it. Read through `staffing_from_decision`, the one sanctioned
    reader of the decision's cannot-staff collection. Two things hold a queued turn: the provider's
    refusal until its reset, and the project's token budget for an autonomous turn (F441).
    """
    from ...provider_allowance import hold_busy_reason, provider_hold

    reasons: List[str] = []
    for agent in dict.fromkeys(
        task_attribution.staffing_from_decision(decision).unstaffable.values()
    ):
        hold = await provider_hold(session, project_id, agent)
        if hold is not None:
            reasons.append(hold_busy_reason(agent, hold))
        elif await _token_budget_holds(session, project_id, agent):
            reasons.append(f"{agent} is held by the project's spent token budget")
    return reasons


async def _token_budget_holds(session: AsyncSession, project_id: str, agent: str) -> bool:
    """Whether *agent* is idle with a queued turn the spent token budget keeps from starting.

    The same two conditions `turn_scheduler._attempt_turn` refuses on: the budget is exhausted and
    the turn it would build carries no operator input, which a spent budget lets through.
    """
    from ...db.models import Project, Run
    from ...inbound_queue import project_limits, queued_entries, select_turn
    from ...turn_scheduler import conversations_with_running_turn
    from ...usage_accounting import project_budget_state

    entries = await queued_entries(session, project_id, agent)
    project = await session.get(Project, project_id)
    if project is not None and project.profiles_run_in_parallel:
        # A running run holds only its own conversation while the switch is on (start algorithm,
        # step 1): the budget still holds whatever turn the rest of the queue would start.
        running = await conversations_with_running_turn(session, project_id, agent)
        entries = [entry for entry in entries if entry.conversation_id not in running]
    else:
        busy = await session.execute(
            select(Run.id)
            .where(Run.project_id == project_id, Run.agent == agent, Run.status == "running")
            .limit(1)
        )
        if busy.scalar_one_or_none() is not None:
            return False
    hop_budget, cap = await project_limits(session, project_id)
    _controlling, turn = select_turn(entries, hop_budget, cap)
    if not turn or any(entry.origin_type == "operator" for entry in turn):
        return False
    return bool((await project_budget_state(session, project_id))["exhausted"])


async def _job_loop(session: AsyncSession, job: AIJob) -> Optional[Loop]:
    return (await session.execute(select(Loop).where(Loop.job_id == job.id))).scalars().first()


async def _newest_job_run(session: AsyncSession, job_id: str) -> Optional[JobRun]:
    result = await session.execute(
        select(JobRun).where(JobRun.job_id == job_id).order_by(JobRun.fired_at.desc()).limit(1)
    )
    return result.scalar_one_or_none()


@router.post("/{job_id}/run")
async def run_job(
    job_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
    agent_identity: Optional[str] = Header(default=None, alias="X-AgentWeave-Agent"),
    run_identity: Optional[str] = Header(default=None, alias="X-AgentWeave-Run"),
):
    """Fire a job immediately."""
    project_id, _ = project
    await _require_agent_job_allowance(session, project_id, agent_identity, run_identity)
    job = await session.get(AIJob, job_id)
    if job is None or job.project_id != project_id:
        raise HTTPException(status_code=404, detail="Job not found")

    # Before the `enabled` check, because "disabled" names a remedy (enable it) that F222's guard
    # in `update_job` refuses. Also covers a row a pre-F222 Hub left enabled and archived.
    if job.archived_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_archived_job_detail(job))

    if not job.enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job is disabled",
        )

    # Fire the job via scheduler (handles stats, history, next_run, messaging)
    try:
        from ...scheduler import get_scheduler

        scheduler = get_scheduler()
        if not scheduler:
            exc = RuntimeError("Job scheduler not available")
            await _record_job_run_failure(
                session, job, "manual", exc, requested_by_run_id=run_identity
            )
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))

        # Which firing wrote the newest row is the question, not what the newest row says (design
        # D11 of `a-spent-allowance-holds-the-queue`, findings F127 and F369). The busy guard and
        # F23's in-flight decision both decline without writing one, and a continuing stall counts
        # into an earlier row, so after any of them the newest row is an earlier firing's.
        earlier_run = await _newest_job_run(session, job_id)
        earlier_run_id = earlier_run.id if earlier_run is not None else None
        # An `int` copy, not `earlier_run.tick_count` read later: `earlier_run` is the session's
        # identity-mapped row, so after the firing it is the *same object* as `latest_run` and a
        # later read compares the row's count with itself (design D3 of
        # `pressing-run-names-the-reason-that-held`).
        earlier_ticks = earlier_run.tick_count if earlier_run is not None else None
        # Every row that existed before the press: a wide flow's one firing writes a `JobRun` per
        # agent it starts, and the press named only the newest of them (F731).
        rows_before = set(
            (await session.execute(select(JobRun.id).where(JobRun.job_id == job_id)))
            .scalars()
            .all()
        )

        # Pass the session to avoid duplicate work
        success = await scheduler._fire_job_internal(job, trigger="manual", session=session)

        latest_run = await _newest_job_run(session, job_id)
        wrote_row = latest_run is not None and latest_run.id != earlier_run_id
        job_run_id = latest_run.id if latest_run is not None and wrote_row else "unknown"
        written = (
            (
                await session.execute(
                    select(JobRun)
                    .where(JobRun.job_id == job_id, JobRun.id.not_in(rows_before or {""}))
                    .order_by(JobRun.fired_at, JobRun.id)
                )
            )
            .scalars()
            .all()
        )
        if written:
            # Only rows this firing wrote. Stamping an earlier one erased an agent's attribution
            # with an operator's `None`, or claimed another firing for the agent pressing Run.
            for row in written:
                row.requested_by_run_id = run_identity
            await session.commit()

        if not success:
            # `_fire_job_internal` already persisted the right event (job_run_skipped or
            # job_run_failed) and set the JobRun's own status/error_summary — this branch
            # only translates that into the right HTTP response, it must not persist a
            # second, duplicate event on top of what was already recorded.
            #
            # A row is this press's answer only where it wrote the row or counted into it (a
            # continuing stall bumps `tick_count` on an earlier row). Any other newest row is an
            # earlier firing's, and reading it answered F373's press with a stale stall reason.
            counted = (
                not wrote_row
                and latest_run is not None
                and latest_run.id == earlier_run_id
                and latest_run.tick_count != earlier_ticks
            )
            answered_by_row = wrote_row or counted
            if answered_by_row and latest_run.status == "skipped":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=latest_run.error_summary or "Job was skipped.",
                )
            if answered_by_row and latest_run.status == "failed":
                from ...scheduler import agent_unfirable_reason

                # F925: a firing refused for its agent being gone or archived is the operator's to
                # fix, not the Hub's failure; the row's own sentence is the answer.
                unfirable = await agent_unfirable_reason(session, project_id, job.agent)
                if unfirable and latest_run.error_summary == unfirable:
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=unfirable)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=latest_run.error_summary or "Failed to fire job",
                )
            # Below here the press wrote nothing and counted into nothing (or the row is not a
            # decline's: a concurrent tick's `in_progress` row is not this press's failure).
            loop = await _job_loop(session, job)
            if loop is not None:
                # The first question the firing asked, asked again (F127's own shape of the fix).
                # Its refusal writes nothing, so without this the branches below re-derived a
                # decision the firing never reached: *"already being worked … nothing is wrong"*
                # for an agent the provider is refusing, and 500 for one merely mid-turn.
                from ...scheduler import (
                    BUSY_EMPTY_QUEUE,
                    BUSY_LOOP_SCOPE,
                    _loop_flow_busy_refusal,
                )

                refusal = await _loop_flow_busy_refusal(session, loop, job.agent)
                if refusal is not None:
                    # Name the condition that held (design D2), and only that one. Telling the
                    # operator nobody else is free when somebody is would send them to free an
                    # agent, which changes nothing: what an empty loop lacks is work, and a loop
                    # without a document gives its work to one agent whoever is free.
                    documentless = loop.spec_document_id is None
                    if refusal.condition == BUSY_EMPTY_QUEUE:
                        why = (
                            "this loop's queue holds no open task"
                            if documentless
                            else "this loop's queue holds no open task for another agent to take"
                        )
                    elif refusal.condition == BUSY_LOOP_SCOPE:
                        why = f"this loop's work goes only to {job.agent}, the agent its job names"
                    else:
                        why = "no other agent is free to take this loop's work"
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"{refusal.reason}, and {why}. Nothing was started.",
                    )
            # Finding F48. A firing that declined because every candidate is already being worked
            # (`DECISION_IN_FLIGHT`) deliberately records **nothing** — that is F23's own reasoning,
            # since the agents' running rows already carry the fact. So there is no fresh `JobRun`
            # to read a status off, `latest_run` is some *earlier* firing, and the branch below
            # reported "Failed to fire job" for a loop in perfect health.
            #
            # Reachable before this change and much more so after F45, which parks every dispatched
            # review in flight — pressing Run while a review is out is now the ordinary case, and
            # the operator was being told their flow had broken.
            in_flight = await _loop_in_flight_decision(session, job)
            if in_flight is None:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    # Also reached where an in-flight firing's work finished before the re-ask.
                    detail="Failed to fire job",
                )
            if (
                in_flight.checks_waits
                and not task_attribution.staffing_from_decision(in_flight).unstaffable
            ):
                # Waiting only on the project's checks (`checks-run-before-anyone-reviews`, D6):
                # nobody is working the tasks, the Hub is checking them.
                waits = "; ".join(
                    f"{task_id}: {wait.reason}" for task_id, wait in in_flight.checks_waits
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "This loop's finished work is waiting for the project's checks before it "
                        f"is reviewed ({waits}). Nothing was started, and nothing is wrong."
                    ),
                )
            held = await _held_in_flight_reasons(session, project_id, in_flight)
            if held:
                # Staffed and queued, not worked: the provider is refusing the agent until its
                # reset, so neither "already being worked" nor "nothing is wrong" is true.
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "Every task on this loop's queue is staffed, but "
                        f"{'; '.join(held)}. The queued input is delivered when the hold lifts. "
                        "Nothing was started."
                    ),
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Every task on this loop's queue is already being worked. Nothing was started, "
                    "and nothing is wrong — the next firing picks up whatever finishes."
                ),
            )

    except HTTPException:
        raise
    except Exception as e:
        await _record_job_run_failure(session, job, "manual", e, requested_by_run_id=run_identity)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fire job: {_safe_error_summary(e)}",
        ) from e

    # Note: sse_manager.broadcast("job_fired") is already done by _fire_job_internal
    # We only return the success response here to avoid duplicate events
    answer = {
        "success": True,
        "job_id": job_id,
        "job_run_id": job_run_id,
        "job_run_ids": [row.id for row in written],
    }
    # F596: a firing whose message the queue keeps for a repair (no runner bound) is a wait, not a
    # failure; the press says why, as an operator trigger to the same agent does.
    if wrote_row and latest_run.status == "in_progress" and latest_run.conversation_id:
        waiting = (
            (
                await session.execute(
                    select(InboundQueueEntry.waiting_reason).where(
                        InboundQueueEntry.conversation_id == latest_run.conversation_id,
                        InboundQueueEntry.state == "queued",
                    )
                )
            )
            .scalars()
            .first()
        )
        if waiting:
            answer["waiting_reason"] = waiting
    return answer
