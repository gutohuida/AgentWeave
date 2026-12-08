"""Task endpoints — POST/GET/GET{id}/PATCH."""

import asyncio
from datetime import datetime, timezone
from typing import (
    Annotated,
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Literal,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import Field
from sqlalchemy import case, func, inspect, literal_column, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.util import identity_key

from ... import (
    agent_profiles,
    deletion,
    dependency_gate,
    loop_history,
    loose_close,
    project_workspace,
    readable_ids,
    send_back_faults,
    spec_identity,
    spec_lifecycle,
    spec_reading,
    spec_tags,
    task_dependency_writer,
    task_stage,
)
from ...agent_activity import latest_activity_by_agent
from ...agent_roster import assignee_refusal
from ...agent_status import effective_heartbeat_status
from ...auth import get_project
from ...db.engine import get_session
from ...db.models import (
    Agent,
    AgentHeartbeat,
    AIJob,
    Build,
    EvidenceReview,
    Loop,
    Project,
    Question,
    RequirementEvidence,
    Run,
    RunDivergence,
    SpecDocument,
    SpecRequirement,
    Task,
    TaskDependency,
    TaskIntegration,
    TaskRequirementLink,
    TaskRequirementReference,
)
from ...launchability import is_read_only_agent, read_only_work_sentence
from ...requirement_evidence import REJECTED as EVIDENCE_REJECTED
from ...requirement_links import LinkRefusedError, absorb_free_text, link, resolve_identifiers
from ...run_task_binding import (
    TERMINAL_FOR_BINDING,
    proceeded_without_answer_reason,
    reason_from_question,
    release_bindings_to,
    release_reason,
    withdraw_review_entries_for,
)
from ...schemas.common import RequestModel
from ...schemas.tasks import (
    TaskCreate,
    TaskDependencyRef,
    TaskIntegrationSummary,
    TaskListResponse,
    TaskResponse,
    TaskUpdate,
)
from ...spec_lifecycle import Actor as SpecActor
from ...sse import defer_broadcast, sse_manager
from ...task_transition_service import (
    GateUnsatisfiedError,
    HandedOver,
    TransitionRefusedError,
    apply_transition,
    ask_approval_git_first,
    builder_profile,
    guard_entry_status,
    history_for,
    hub_written_documents,
    is_free_mover,
    prerequisite_filer_refusal,
    prerequisite_wait_refusal,
    retry_integration,
    run_fast_checks_before_completion,
    stop_for_prerequisites,
)
from ...task_transitions import (
    ACTOR_OPERATOR,
    FAULT_SIDES,
    SEND_BACK_CLASSES,
    STATUS_BLOCKED,
    TERMINAL_STATUSES,
    WITH_REVIEWER_STATUSES,
    Actor,
    allowed_map_for,
    allowed_targets,
    free_targets,
    operator,
)
from ...utils import persist_event, short_id

router = APIRouter(prefix="/tasks", tags=["tasks"])


async def _operator_task_id(
    task_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> str:
    """The stored id a path's task names (`readable_ids.resolve`): the one door to the routes below,
    so nothing past it sees a readable id. `test_tickets_have_readable_ids` fails a route without.
    """
    return await readable_ids.resolve(session, project[0], task_id)


async def _operator_prerequisite_id(
    depends_on: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> str:
    return await readable_ids.resolve(session, project[0], depends_on)


OperatorTaskId = Annotated[str, Depends(_operator_task_id)]
OperatorPrerequisiteId = Annotated[str, Depends(_operator_prerequisite_id)]


def _task_response(
    task: Task,
    heartbeat: Optional[AgentHeartbeat] = None,
    *,
    has_open_divergence: bool = False,
    latest_integration: Optional[TaskIntegration] = None,
    approval_report: Optional[List[Any]] = None,
) -> TaskResponse:
    response = TaskResponse.model_validate(task)
    effective_status, effective_message = effective_heartbeat_status(heartbeat)
    response.assignee_status = effective_status if task.assignee else None
    response.assignee_status_msg = effective_message
    response.assignee_last_seen = heartbeat.timestamp if heartbeat else None
    response.has_open_divergence = has_open_divergence
    response.latest_integration = (
        TaskIntegrationSummary.model_validate(latest_integration)
        if latest_integration is not None
        else None
    )
    response.approval_report = list(approval_report or [])
    response.files = list(task.declared_files or [])
    return response


async def _attach_requirements(
    session: AsyncSession, responses: List[TaskResponse], *, project_id: str
) -> List[TaskResponse]:
    """Fill in what each task serves, what that requirement says, and what resolved to nothing.

    Batched across the whole page rather than queried per task: a board with a
    hundred cards would otherwise take two hundred round trips to answer a
    question that is two joins.

    The **wording** comes from the document, never from the row — `SpecRequirement` holds only a
    digest, precisely so it cannot come to disagree with the document about what a requirement says.
    One file read per distinct document, so the cost is a function of how many specifications a
    board draws on rather than how finely the work was decomposed.

    An identifier alone is only actionable by a reader who can open the document, which for an agent
    was not true at all until recently. Carrying the statement is what makes a task independently
    workable.
    """
    task_ids = [response.id for response in responses]
    if not task_ids:
        return responses

    links = await session.execute(
        select(TaskRequirementLink.task_id, SpecRequirement)
        .join(SpecRequirement, SpecRequirement.id == TaskRequirementLink.requirement_id)
        .where(TaskRequirementLink.task_id.in_(task_ids))
        .order_by(SpecRequirement.identifier)
    )
    rows = list(links)

    # Degrading is the requirement, not caution: `resolve_project_workspace` raises when a project's
    # directory has moved, and a task board must not fail because a specification is unreachable.
    wording: dict[str, dict] = {}
    try:
        workspace = await project_workspace.resolve_project_workspace(session, project_id)
        payloads = await spec_reading.payloads_for_documents(
            session, workspace, [requirement.document_id for _, requirement in rows]
        )
        wording = {
            document_id: spec_reading.statements_by_key(payload)
            for document_id, payload in payloads.items()
        }
    except Exception:
        wording = {}

    # `requirement_coverage._state` now has a `rejected` state for a requirement whose only
    # current-digest evidence was turned down, but that state only holds while every row is
    # rejected — the moment a task acquires *any* other evidence (awaiting, accepted), coverage
    # moves on and the rejection stops being visible there. This signal is independent of coverage
    # state for that reason: it names the rejection even after a later acceptance moves coverage to
    # `verified`, so approving the task above it is never silent about an earlier turned-down
    # attempt. Scoped to the current digest, the same way coverage itself is: a rejection against a
    # since-reworded requirement said nothing about what the requirement now asks for the day it was
    # rejected, so it should not read as a live warning here either.
    rejected_by_requirement: dict[str, dict] = {}
    requirement_ids = {requirement.id for _, requirement in rows}
    if requirement_ids:
        current_digest = {requirement.id: requirement.digest for _, requirement in rows}
        review_rows = await session.execute(
            select(
                RequirementEvidence.requirement_id,
                RequirementEvidence.digest,
                EvidenceReview.reason,
            )
            .join(EvidenceReview, EvidenceReview.evidence_id == RequirementEvidence.id)
            .where(
                RequirementEvidence.requirement_id.in_(requirement_ids),
                RequirementEvidence.review_state == EVIDENCE_REJECTED,
                EvidenceReview.decision == EVIDENCE_REJECTED,
            )
            .order_by(EvidenceReview.created_at.desc())
        )
        for requirement_id, digest, reason in review_rows:
            if digest != current_digest.get(requirement_id):
                continue
            entry = rejected_by_requirement.setdefault(
                requirement_id, {"count": 0, "reason": reason}
            )
            entry["count"] += 1

    # `.order_by(SpecRequirement.identifier)` above sorts as text, so `FR-11` lands between `FR-1`
    # and `FR-2`; the links are re-sorted with `spec_identity.natural_key` below.
    by_task: dict[str, list] = {}
    for task_id, requirement in rows:
        stated = wording.get(requirement.document_id, {}).get(requirement.key) or {}
        rejection = rejected_by_requirement.get(requirement.id)
        by_task.setdefault(task_id, []).append(
            {
                "identifier": requirement.identifier,
                "requirement_id": requirement.id,
                "document_id": requirement.document_id,
                "state": requirement.state,
                "anchor": requirement.anchor,
                "key": requirement.key,
                # Null where the document no longer words it — which is what a retired requirement
                # is, and the honest answer rather than a stale copy.
                "statement": stated.get("statement"),
                "modal": stated.get("modal"),
                # True only for evidence rejected against the requirement's *current* digest — see
                # the query above. Kept independent of coverage's `rejected` state: this stays true
                # even after a later acceptance moves `state` on to `verified`.
                "has_rejected_evidence": rejection is not None,
                "rejected_evidence_count": rejection["count"] if rejection else 0,
                "latest_rejection_reason": rejection["reason"] if rejection else None,
            }
        )

    references = await session.execute(
        select(TaskRequirementReference).where(TaskRequirementReference.task_id.in_(task_ids))
    )
    unresolved: dict[str, list] = {}
    for reference in references.scalars().all():
        unresolved.setdefault(reference.task_id, []).append(
            {"reference": reference.reference, "reason": reference.reason}
        )

    for links in by_task.values():
        links.sort(key=lambda item: spec_identity.natural_key(item["identifier"]))

    for response in responses:
        response.requirement_links = by_task.get(response.id, [])
        response.unresolved_requirements = unresolved.get(response.id, [])
        # Derived from the links already fetched — no extra query. Unresolved references are
        # deliberately excluded: they round-trip as `unresolved_requirements`, and including them
        # here would invite a GET→PATCH cycle to resubmit a reference that already failed.
        response.requirement_ids = [item["identifier"] for item in response.requirement_links]
    # Each build task's checker beside its builder, from the build's people
    # (`hand-only-places-on-the-board`). Here because every task read passes through this.
    build_task_ids = [response.id for response in responses if response.build_id]
    if build_task_ids:
        from ... import builds

        build_tasks = await _tasks_held_or_read(session, build_task_ids)
        # Read once and held here, before the two helpers below: each finds its builds with
        # `session.get`, which answers from the session's identity map only while something still
        # holds the row. Without this list a page of 90 builds read them 180 times, one by one.
        build_rows = (
            (
                await session.execute(
                    select(Build).where(
                        Build.id.in_({task.build_id for task in build_tasks if task.build_id})
                    )
                )
            )
            .scalars()
            .all()
        )
        checkers = await builds.checkers_by_task(session, build_tasks)
        for response in responses:
            if response.build_id:
                response.checker = checkers.get(response.id)
        marks = await builds.default_marks_by_task(session, build_tasks)
        for response in responses:
            response.builder_by_default = marks.get(response.id, {}).get("builder", False)
            response.checker_by_default = marks.get(response.id, {}).get("checker", False)
        pr_hosts_by_project = {
            project_id: await builds.project_pr_host(session, project_id)
            for project_id in {row.project_id for row in build_rows}
        }
        pull_requests_by_build = {
            row.id: builds.pull_request_view(row, pr_hosts_by_project[row.project_id])
            for row in build_rows
        }
        for response in responses:
            if response.build_id:
                response.pull_request = pull_requests_by_build.get(response.build_id)
    return responses


async def _tasks_held_or_read(session: AsyncSession, task_ids: Sequence[str]) -> List[Task]:
    """The tasks *task_ids* names: those this session already holds, loaded and unexpired, from its
    identity map, and only the rest read -- the task list has just read its whole page."""
    held: List[Task] = []
    missing: List[str] = []
    for task_id in task_ids:
        task = session.identity_map.get(identity_key(Task, task_id))
        if task is not None and not inspect(task).expired_attributes:
            held.append(task)
        else:
            missing.append(task_id)
    if missing:
        held.extend((await session.execute(select(Task).where(Task.id.in_(missing)))).scalars())
    return held


async def _attach_dependencies(
    session: AsyncSession, responses: List[TaskResponse], *, project_id: str
) -> List[TaskResponse]:
    """Fill in what each task depends on, what depends on it, and whether that's worth flagging.

    Batched across the whole page for the same reason `_attach_requirements` is (task 7.1): one
    query for every edge touching this page, not one per task. `dependency_state` (task 7.2) is
    derived from the same rows rather than a second call into `dependency_gate.evaluate` — that
    module answers "may this task start", scoped to one task; this answers "what should the read
    model say", scoped to a page, and the two are the same join read two different ways.
    """
    task_ids = [response.id for response in responses]
    if not task_ids:
        return responses

    edges = (
        await session.execute(
            select(TaskDependency.task_id, TaskDependency.depends_on_task_id).where(
                TaskDependency.project_id == project_id,
                (
                    TaskDependency.task_id.in_(task_ids)
                    | TaskDependency.depends_on_task_id.in_(task_ids)
                ),
            )
        )
    ).all()
    if not edges:
        return responses

    other_ids = {tid for pair in edges for tid in pair} - set(task_ids)
    by_response = {response.id: response for response in responses}
    known = {
        response.id: {
            "id": response.id,
            "readable_id": response.readable_id,
            "title": response.title,
            "status": response.status,
            "spec_document_id": response.spec_document_id,
        }
        for response in responses
    }
    if other_ids:
        other_rows = await session.execute(
            select(Task.id, Task.readable_id, Task.title, Task.status, Task.spec_document_id).where(
                Task.id.in_(other_ids)
            )
        )
        for other_id, other_readable, title, other_status, other_document_id in other_rows:
            known[other_id] = {
                "id": other_id,
                "readable_id": other_readable,
                "title": title,
                "status": other_status,
                "spec_document_id": other_document_id,
            }

    prerequisites: dict[str, list] = {}
    dependents: dict[str, list] = {}
    for task_id, depends_on_task_id in edges:
        if task_id in by_response and depends_on_task_id in known:
            prerequisites.setdefault(task_id, []).append(known[depends_on_task_id])
        if depends_on_task_id in by_response and task_id in known:
            dependents.setdefault(depends_on_task_id, []).append(known[task_id])

    for response in responses:
        own_prerequisites = prerequisites.get(response.id, [])
        response.prerequisites = [TaskDependencyRef(**entry) for entry in own_prerequisites]
        response.dependents = [
            TaskDependencyRef(**entry) for entry in dependents.get(response.id, [])
        ]
        rejected = [
            p for p in own_prerequisites if p["status"] == dependency_gate.PERMANENTLY_UNMET_STATUS
        ]
        unmet = [
            p
            for p in own_prerequisites
            if p["status"] != dependency_gate.MET_STATUS
            and p["status"] != dependency_gate.PERMANENTLY_UNMET_STATUS
        ]
        if response.status in ("in_progress", STATUS_BLOCKED) and (rejected or unmet):
            # Already started, and a prerequisite no longer clears the gate that let it start —
            # design D8's "flagged, not stopped". The gate itself only guards the edges that begin
            # work, so this state is read-model-only: nothing in `task_transition_service` reacts
            # to it.
            #
            # `blocked` counts too, and always should have: it is reachable only from
            # `in_progress`, so a waiting task has always started, and rendering one `gated` said
            # the work had not begun. Wrong before ask-time parking and only widened by it — before
            # this change a task was `blocked` for the moments between its run ending and the
            # operator answering, and now it is `blocked` for the whole of every wait.
            #
            # Coupled to the resume ungating in `task_transition_service`, in both directions
            # (design D5): reading a waiting task as "flagged, not stopped" while the gate could
            # still stop it permanently would make the board state something false, and ungating
            # without this would leave a resumable task rendered `gated`. Neither half ships alone.
            response.dependency_state = "running_on_regressed"
        elif rejected:
            response.dependency_state = "gated_on_rejected"
        elif unmet:
            response.dependency_state = "gated"
        else:
            response.dependency_state = None
    return responses


async def _attach_awaiting_answer(
    session: AsyncSession, responses: List[TaskResponse], *, project_id: str
) -> List[TaskResponse]:
    """Say which tasks have a live run waiting on an unanswered question (F14).

    **The reason this field was added has been fixed, and this is what it is still for.** Until
    `a-task-waits-while-its-run-waits`, a task reached `blocked` only when the asking run *ended*
    with the question still open, so for the whole of every wait the board read `in_progress` with
    no `blocked_reason` — it claimed the work was progressing while the answer sat on the
    operator's desk. The agent-facing question routes now park the task at ask time, so the status
    itself carries the ordinary case.

    Two cases it does not carry, and this reports both (design D9):

    * a run bound to a task that **cannot** park — `under_review`, `pending`, `assigned` — is still
      waiting, and `block_task_for_question` correctly leaves that task alone;
    * a batch where one question is answered releases the task while the run waits on the rest.

    Derived per request and never stored: the durable record is the question row, and a second copy
    on the task would be one more thing that can disagree with it — the same reasoning as
    `has_open_divergence` and `dependency_state`.

    Two ways a task is waiting, both counted:

    * a **running** run bound to the task asked it — the case the status cannot show;
    * the question already names the task in `blocked_task_id` — the parked case, so a `blocked`
      card and a `under_review` one waiting on the same thing read alike.

    Only `blocking=True`, unanswered, undeclined questions whose wait has not ended count,
    matching `unanswered_blocking_question` exactly: a non-blocking `ask_user` is a note the agent
    left while carrying on, a declined question is one the operator has already closed, and a
    question whose wait ended is one nobody is waiting on any more (design D6).
    """
    task_ids = {response.id for response in responses}
    if not task_ids:
        return responses

    rows = await session.execute(
        select(Question, Run.task_id)
        .outerjoin(Run, Run.id == Question.created_by_run_id)
        .where(
            Question.project_id == project_id,
            Question.blocking.is_(True),
            Question.answered.is_(False),
            Question.declined.is_(False),
            Question.wait_ended_at.is_(None),
        )
        .where(
            Question.blocked_task_id.in_(task_ids)
            | ((Run.status == "running") & Run.task_id.in_(task_ids))
        )
        .order_by(Question.created_at, Question.batch_index)
    )
    # Earliest first and `setdefault`: a run that asked several is waiting on the first thing it
    # got stuck on, which is the more useful thing to name — the same choice
    # `unanswered_blocking_question` makes with its ORDER BY.
    waiting: dict[str, Question] = {}
    for question, run_task_id in rows:
        for candidate in (question.blocked_task_id, run_task_id):
            if candidate in task_ids:
                waiting.setdefault(candidate, question)

    for response in responses:
        question = waiting.get(response.id)
        if question is not None:
            response.awaiting_answer_reason = reason_from_question(question)
    return responses


async def _attach_proceeded_without_answer(
    session: AsyncSession, responses: List[TaskResponse], *, project_id: str
) -> List[TaskResponse]:
    """Say which tasks were carried on without the operator's answer (F60).

    Measured live: an agent asked four blocking questions, waited out its deadline, chose for
    itself and completed the task. The question stayed unanswered and undeclined, the task read
    `completed`, and nothing anywhere said a decision had been taken without anybody. The operator
    answered five minutes later, choosing an option the agent had not shipped.

    **No condition on `answered`** (design D7), and the reason belongs here rather than in the
    proposal because it is the non-obvious half: an answer arriving afterwards must not clear this.
    That is the exact moment the record becomes most misleading — the question would read answered,
    the task would read clean, and the code would carry a decision neither of them names.

    Two arms, the same shape `_attach_awaiting_answer` uses:

    * the question names this task in `blocked_task_id` — the parked case;
    * a run bound to this task asked it — the case that never parked, because
      `block_task_for_question` records `blocked_task_id` only where the task was `in_progress` or
      already `blocked`. A run bound to a task in `under_review` waits out the full deadline,
      decides for itself and carries on, and keying on `blocked_task_id` alone would leave that
      task carrying nothing. That is F60's own shape with a different starting status, and the
      requirement is written as "where a task's wait for an answer ended without one", not "where a
      task was parked".

    The second arm drops `_attach_awaiting_answer`'s `Run.status == "running"` condition,
    deliberately: that condition is there because a live wait needs a live run, and this record is
    permanent and looks backwards.

    A question declined **before** its wait was recorded as ended never appears here, because
    `wait_ended_at` is not stamped on one (`run_task_binding.record_wait_ended`): the tool returns
    early on a decline rather than waiting out the deadline, and a decline is a decision the
    operator made and handed back, not silence. A decline *after* the record leaves it, and the
    task then reads "Proceeded without your answer", which is true: the run did proceed without it.
    """
    task_ids = {response.id for response in responses}
    if not task_ids:
        return responses

    rows = await session.execute(
        select(Question, Run.task_id)
        .outerjoin(Run, Run.id == Question.created_by_run_id)
        .where(
            Question.project_id == project_id,
            Question.blocking.is_(True),
            Question.wait_ended_at.isnot(None),
        )
        .where(Question.blocked_task_id.in_(task_ids) | Run.task_id.in_(task_ids))
        .order_by(Question.created_at, Question.batch_index)
    )
    # Earliest first and `setdefault`, matching `_attach_awaiting_answer`: a run that asked several
    # and waited them all out names the first thing it got stuck on.
    proceeded: dict = {}
    for question, run_task_id in rows:
        for candidate in (question.blocked_task_id, run_task_id):
            if candidate in task_ids:
                proceeded.setdefault(candidate, question)

    for response in responses:
        question = proceeded.get(response.id)
        if question is not None:
            response.proceeded_without_answer_reason = proceeded_without_answer_reason(question)
    return responses


_WAITS_FOR_ITS_HOLDER = ("assigned", "revision_needed")


async def _attach_queue_state(
    session: AsyncSession, responses: List[TaskResponse], project_id: str
) -> None:
    """What the board says of work the queue is holding: an approved task still landing, and an
    open task of a finished build's flow whose cap or window keeps it from being handed out."""
    from ... import builds, landing_queue
    from ...db.models import TaskLanding

    approved = {r.id for r in responses if r.status == "approved"}
    if approved:
        landing = await session.execute(
            select(TaskLanding.task_id).where(
                TaskLanding.project_id == project_id,
                TaskLanding.task_id.in_(approved),
                TaskLanding.state.in_(landing_queue.OPEN),
            )
        )
        waiting = set(landing.scalars())
        for response in responses:
            response.waiting_to_land = response.id in waiting
    closed = ("approved", "rejected")
    loops = {r.loop_id for r in responses if r.loop_id and r.status not in closed}
    if not loops:
        return
    finished = await session.execute(
        select(Build).where(Build.loop_id.in_(loops), Build.state == builds.FINISHED)
    )
    held: Dict[str, str] = {}
    for build in finished.scalars():
        verdict = await builds.may_hand_out(session, build)
        reason = verdict.stop_reason or verdict.wait_reason
        if build.loop_id and reason:
            held[build.loop_id] = reason
    for response in responses:
        if response.loop_id in held and response.status not in closed:
            response.queue_held_reason = held[response.loop_id]


async def _attach_assignee_liveness(
    session: AsyncSession, responses: List[TaskResponse], *, project_id: str
) -> List[TaskResponse]:
    """Make the board agree with the rail and the panels about what an agent is doing (F6, F17).

    Both of this response's assignee fields were derived from `AgentHeartbeat` rows alone, and a
    Hub-spawned agent writes none — so a card whose agent was mid-run reported `assignee_status:
    "idle"` and `assignee_last_seen: null` about an agent that was, at that moment, working. The
    stress-test drive caught the status half as F6 and the timestamp half as F17.

    `agents.py` and `projects.py` already correct for this, each with a comment saying the two must
    not disagree about the same agent. The board was the third surface and the only one still
    reading heartbeats alone, so its cards contradicted the rail beside them.

    The precedence is copied from `agents.py`, deliberately and exactly: a live `Run` row wins over
    whatever the heartbeat said, including a `stalled` one, and clears the status message with it.
    That is not a claim that a run row is better evidence of health than a heartbeat — it is the
    only way the board and the rail can describe one agent the same way, which is the whole of what
    F6 reported. If that precedence is ever reconsidered it has to be reconsidered in one place for
    both surfaces, not softened here.

    `last_seen` is only ever filled in, never overwritten downward, because a missing timestamp is
    the defect and any observed one is an improvement on it.

    This also makes D12's live-pulse cue reachable rather than merely specified: `TaskCard` pulses
    on `assignee_status === "running"`, which since the watchdog was deleted no managed agent could
    ever report.
    """
    await _attach_queue_state(session, responses, project_id)
    # The page's off-page prerequisites and dependents are staged in the same pass as the page:
    # a second `attach_stages` for them read every one of its tables again.
    off_page = await _off_page_refs(session, responses, project_id=project_id)
    await task_stage.attach_stages(session, [*responses, *off_page], project_id=project_id)
    _attach_dependency_stages(responses, off_page)
    await _attach_failed_checks(session, responses, project_id=project_id)
    assignees = {response.assignee for response in responses if response.assignee}
    if not assignees:
        return responses

    running = await session.execute(
        select(Run.agent, Run.task_id).where(
            Run.project_id == project_id,
            Run.agent.in_(assignees),
            Run.status == "running",
        )
    )
    tasks_being_run: Dict[str, Set[Optional[str]]] = {}
    for name, run_task in running:
        tasks_being_run.setdefault(name, set()).add(run_task)
    agents_with_active_run = set(tasks_being_run)
    activity = await latest_activity_by_agent(session, project_id, assignees)

    for response in responses:
        if not response.assignee:
            continue
        if response.assignee in agents_with_active_run:
            response.assignee_status = "running"
            response.assignee_status_msg = None
            # Work that could go ahead and is waiting for its holder's other turn (F1112): the
            # board says on whom and since when, from when the task last moved.
            if (
                response.status in _WAITS_FOR_ITS_HOLDER
                and response.id not in tasks_being_run[response.assignee]
            ):
                response.waiting_on = response.assignee
                response.waiting_since = response.updated
        seen = activity.get(response.assignee)
        if seen is not None:
            response.assignee_last_seen = seen
    return responses


async def _attach_failed_checks(
    session: AsyncSession, responses: List[TaskResponse], *, project_id: str
) -> None:
    """How many of each task's latest check run's checks failed, for the card's marker
    (`task-card-and-story-redesign` FR-5); left null for a task whose checks never ran.

    "Latest" is the run `GET /tasks/{id}/checks` lists first, which is the run the Work view names,
    so the card's count and the rows it points at are the same checks. A check that could not run
    is not counted: it is its own state, neither the work's failure nor a pass. A failure on the known-failing
    list is not counted: the Work view says it as "fails on main too", not as one of the work's.
    One query for the page, the newest run per task picked by a window rather than read per card.
    """
    from ... import project_checks
    from ...db.models import TaskCheckRun

    task_ids = [response.id for response in responses]
    if not task_ids:
        return
    # Ranked by id alone, and the results read for the newest only: every run carries its checks'
    # results, and a window over them would carry every run's.
    newest = (
        select(
            TaskCheckRun.id,
            func.row_number()
            .over(
                partition_by=TaskCheckRun.task_id,
                order_by=(TaskCheckRun.started_at.desc(), TaskCheckRun.id.desc()),
            )
            .label("rank"),
        )
        .where(TaskCheckRun.project_id == project_id, TaskCheckRun.task_id.in_(task_ids))
        .subquery()
    )
    rows = await session.execute(
        select(TaskCheckRun.task_id, TaskCheckRun.results).where(
            TaskCheckRun.id.in_(select(newest.c.id).where(newest.c.rank == 1))
        )
    )
    failed = {
        task_id: sum(
            1
            for result in results or []
            if isinstance(result, dict)
            and project_checks.failed(result)
            and not project_checks.could_not_run(result)
            and not project_checks.preexisting(result)
        )
        for task_id, results in rows
    }
    for response in responses:
        response.failed_checks = failed.get(response.id)


async def stage_reads(
    session: AsyncSession, project_id: str, tasks: Sequence[Task]
) -> Dict[str, Dict[str, Any]]:
    """Each of *tasks*' stage and check state, by task id, derived exactly as the task list derives
    them (`task_stage.attach_stages` over the same prerequisites and open questions), for a read
    other than the task list -- the build view's -- so the two cannot disagree
    (`task-stages-in-the-build-view-and-dependency-map` FR-3, FR-11)."""
    return {
        row["id"]: {"stage": row["stage"], "check_state": row["check_state"]}
        for row in await stage_rows(session, project_id, tasks)
    }


async def stage_rows(
    session: AsyncSession, project_id: str, tasks: Sequence[Task]
) -> List[Dict[str, Any]]:
    """Each of *tasks*' `id` and stage fields (`task_stage_push.STAGE_FIELDS`), JSON-ready and
    worded as the task list's rows word them: what a `task_stage` frame carries (FR-6, FR-11)."""
    from ... import task_stage_push

    responses = [_task_response(task) for task in tasks]
    responses = await _attach_dependencies(session, responses, project_id=project_id)
    responses = await _attach_awaiting_answer(session, responses, project_id=project_id)
    await task_stage.attach_stages(session, responses, project_id=project_id)
    return [
        r.model_dump(mode="json", include={"id", *task_stage_push.STAGE_FIELDS}) for r in responses
    ]


async def _off_page_refs(
    session: AsyncSession, responses: List[TaskResponse], *, project_id: str
) -> List[TaskResponse]:
    """Each prerequisite and dependent of *responses* that is not itself on the page, read and
    given what its `stage` and `check_state` are derived from, ready to be staged beside the page.
    Its own prerequisites are not read: they only word `stage_waits_on`, which a reference does
    not carry."""
    on_page = {r.id for r in responses}
    missing = {
        ref.id
        for r in responses
        for ref in [*(r.prerequisites or []), *(r.dependents or [])]
        if ref.id not in on_page
    }
    if not missing:
        return []
    others = [
        _task_response(task)
        for task in (await session.execute(select(Task).where(Task.id.in_(missing))))
        .scalars()
        .all()
    ]
    return await _attach_awaiting_answer(session, others, project_id=project_id)


def _attach_dependency_stages(responses: List[TaskResponse], off_page: List[TaskResponse]) -> None:
    """Fill each prerequisite's and dependent's `stage` and `check_state` (FR-9, FR-11).

    A task on this page lends its own, already derived; one off the page lends the one derived
    beside the page from `_off_page_refs`, the same derivation `stage_reads` makes, so a map node
    drawn from a prerequisite agrees with the task's own row wherever that row is read. Runs after
    `attach_stages`."""
    own = {r.id: r for r in [*responses, *off_page]}
    for ref in (
        ref for r in responses for ref in [*(r.prerequisites or []), *(r.dependents or [])]
    ):
        read = own.get(ref.id)
        if read is not None:
            ref.stage = read.stage
            ref.check_state = read.check_state


async def task_stage_reads(
    session: AsyncSession, project_id: str, task_ids: Sequence[str]
) -> Dict[str, Dict[str, Any]]:
    """`stage_reads` of the tasks *task_ids* names, for a read that holds ids rather than rows:
    the loop summaries, the builds listing, the Overview (FR-11)."""
    wanted = list(dict.fromkeys(t for t in task_ids if t))
    if not wanted:
        return {}
    tasks = list(
        (
            await session.execute(
                select(Task).where(Task.project_id == project_id, Task.id.in_(wanted))
            )
        )
        .scalars()
        .all()
    )
    return await stage_reads(session, project_id, tasks)


async def _tasks_with_open_divergence(
    session: AsyncSession, project_id: str, task_ids: set[str]
) -> set[str]:
    """Which of `task_ids` currently have a run that dropped them and nothing since.

    Computed rather than stored. The durable record is the divergence row; a flag on the task would
    be a second copy of the same fact, and the first thing it would do is disagree with it.
    """
    if not task_ids:
        return set()
    result = await session.execute(
        select(RunDivergence.task_id)
        .where(RunDivergence.project_id == project_id)
        .where(RunDivergence.task_id.in_(task_ids))
        .where(RunDivergence.resolved_at.is_(None))
        .distinct()
    )
    return {row[0] for row in result}


async def _latest_integrations_by_task(
    session: AsyncSession, project_id: str, task_ids: set[str]
) -> dict[str, TaskIntegration]:
    """The newest integration attempt per task, for the tasks that have ever had one.

    Same shape as `_latest_heartbeats_by_agent`: one query for the whole page rather than one per
    task, ordered newest-first so the first row seen per task is the one kept.

    One approval of a task with several commits writes several rows in one transaction, so they
    share a `created_at` (F1051). The tie is broken by what the approval did, not by whichever row
    SQLite returns first: a failure is what the operator must see, a merge means work landed, and a
    skip ("already in master") is the least informative; rows still tied are ordered by insertion
    (`task_integrations` has a String key, so it is a rowid table).
    """
    if not task_ids:
        return {}
    outcome_rank = case(
        (TaskIntegration.outcome == "failed", 0),
        (TaskIntegration.outcome == "merged", 1),
        else_=2,
    )
    result = await session.execute(
        select(TaskIntegration)
        .where(
            TaskIntegration.project_id == project_id,
            TaskIntegration.task_id.in_(task_ids),
        )
        .order_by(
            TaskIntegration.task_id,
            TaskIntegration.created_at.desc(),
            outcome_rank,
            literal_column("task_integrations.rowid").desc(),
        )
    )
    latest: dict[str, TaskIntegration] = {}
    for row in result.scalars().all():
        latest.setdefault(row.task_id, row)
    return latest


async def _latest_heartbeats_by_agent(
    session: AsyncSession,
    project_id: str,
    agent_names: set[str],
) -> dict[str, AgentHeartbeat]:
    if not agent_names:
        return {}

    result = await session.execute(
        select(AgentHeartbeat)
        .where(
            AgentHeartbeat.project_id == project_id,
            AgentHeartbeat.agent.in_(agent_names),
        )
        .order_by(AgentHeartbeat.agent, AgentHeartbeat.timestamp.desc())
    )
    heartbeats: dict[str, AgentHeartbeat] = {}
    for heartbeat in result.scalars().all():
        heartbeats.setdefault(heartbeat.agent, heartbeat)
    return heartbeats


async def _authorize_loop_task_creation(
    session: AsyncSession, project_id: str, loop_id: str, actor: Actor, task_body: TaskCreate
) -> None:
    """Who may add a task directly to a loop's queue (`2026-08-18-a-loop-writes-its-own-queue`,
    design D1/D7/D8/D10/D12).

    D8 collapses "creator" into `Loop`'s own `AIJob.agent` — there is no separate creator field,
    deliberately, so the operator is always exempt and every other caller is measured against that
    one string.

    D10 generalises D7's "first fire" boundary into a consequence of `Loop.control` (task A1.4):
    control defaults to the operator, so a self-created loop whose control was never delegated
    still needs the operator once it has fired — the same outcome D7 stated directly. Before the
    first fire, the creator's own call is indistinguishable from `create_loop` accepting its
    initial queue (design D2's "definition window") and is let through regardless of delegation,
    exactly as it always was. Once delegated (`POST /loops/{id}/control`), the creator decides for
    itself at any point, `run_count` included — D10's "the creator can decide for himself".

    D12 (task A3.1): a loop that has already ended refuses EVERY caller, the operator included —
    unlike the checks below, which exempt the operator, this is not "who may extend the queue" but
    "does the queue still exist to extend". `Loop.ending_state` is the definitive stopped signal
    (set once, at the same site as `stop_reason`/`stopped_at`, only by the loop's own termination
    path — an operator `toggle_job` pause leaves all three `None`, deliberately: D6 rejected a
    third "paused" state, so a merely-disabled job is not "stopped" in this design's vocabulary).
    The refusal echoes the submitted task back (A3.2) so the caller can resubmit it as one of a new
    loop's `initial_tasks` — D12 explicitly rejects reviving the stopped loop itself, so nothing is
    created automatically here.

    D15 (`2026-08-18-a-loop-writes-its-own-queue`'s A5.3, closed by the 2026-08-19/20 autonomous
    run's P5): matching `actor.agent` to `job.agent` as bare strings, with neither ever checked
    against the `agents` table, meant whoever the *name* currently belonged to controlled the
    loop — not whoever currently holds it as a live `Agent` row. An archived creator's own name
    is still on `job.agent` forever (agent rows are never deleted or renamed), so a `Run` minted
    under that name — however it came to be minted — kept the loop's creator authority after the
    agent behind it was archived. The join below closes that: the name match is necessary but no
    longer sufficient, the creator must also currently resolve to an open `Agent`. Operator
    decision: archiving strips this privilege outright; it is not offered to whoever the name
    might belong to next, because — per `agent-configuration`'s spec and the guard now in
    `trigger_agent_directly` — no run can be minted under an archived name again anyway.
    """
    loop = await session.get(Loop, loop_id)
    if loop is None or loop.project_id != project_id:
        raise HTTPException(status_code=404, detail="Loop not found")
    if loop.ending_state is not None:
        raise HTTPException(
            status_code=403,
            detail={
                "message": (
                    f"This loop stopped ({loop.stop_reason or loop.ending_state}) at "
                    f"{loop.stopped_at.isoformat() if loop.stopped_at else 'an unknown time'} "
                    "and its queue is closed. It will not be revived — create a new loop and "
                    "pass this task as one of its initial_tasks instead."
                ),
                "code": "loop_stopped",
                "ending_state": loop.ending_state,
                "stop_reason": loop.stop_reason,
                "stopped_at": loop.stopped_at.isoformat() if loop.stopped_at else None,
                "offered_task": {
                    "title": task_body.title,
                    "description": task_body.description,
                    "priority": task_body.priority,
                    "assignee": task_body.assignee,
                    "requirements": task_body.requirements,
                    "requirement_ids": task_body.requirement_ids,
                    "spec_document": task_body.spec_document,
                    "acceptance_criteria": task_body.acceptance_criteria,
                    "deliverables": task_body.deliverables,
                    "notes": task_body.notes,
                },
            },
        )
    if actor.is_operator:
        return
    job = await session.get(AIJob, loop.job_id)
    creator_denied = HTTPException(
        status_code=403,
        detail=(
            "Only this loop's creator, or the operator, may add tasks to its queue "
            "directly. Use send_message to ask the creator to add it instead."
        ),
    )
    if job is None or actor.agent != job.agent:
        raise creator_denied
    # A missing `Agent` row is deliberately NOT refused here — a `Run` carrying a name with no
    # roster entry at all is the pre-existing, unrelated shape every other actor-derived test in
    # this codebase already relies on (`_active_run`-style fixtures, and self-registered agents
    # generally, never require a persisted `Agent` row to hold a run). Only a row that positively
    # exists and reads archived strips the privilege — that is the one state D15 is actually
    # about: a name whose original owner is provably gone.
    creator_row = (
        await session.execute(
            select(Agent).where(Agent.project_id == project_id, Agent.name == job.agent)
        )
    ).scalar_one_or_none()
    if creator_row is not None and creator_row.lifecycle == "archived":
        raise creator_denied
    delegated_to_creator = loop.control == "creator"
    if delegated_to_creator:
        return
    if job.run_count > 0:
        raise HTTPException(
            status_code=403,
            detail=(
                "This loop has already fired at least once — adding directly to its own queue "
                "now needs operator approval. Use ask_user to ask the operator to add it, "
                "naming the task and why this loop needs it."
            ),
        )


async def _check_prerequisites(session: AsyncSession, project_id: str, body: TaskCreate) -> None:
    """Refuse a `depends_on` naming this task's own id or a task this project does not have.

    Asked before the task exists, with the same two refusals the dependencies route makes, so a
    create that names a bad prerequisite leaves no task behind. A new task has no dependents, so
    no cycle is possible here; the cycle check stays in `task_dependency_writer` for edges added to
    tasks that already exist.
    """
    wanted = list(dict.fromkeys(body.depends_on or []))
    if not wanted:
        return
    # Named however the caller knows them; the edges and every read after hold the stored id.
    wanted = list(
        dict.fromkeys([await readable_ids.resolve(session, project_id, w) for w in wanted])
    )
    body.depends_on = wanted
    if body.id and body.id in wanted:
        raise HTTPException(
            status_code=422, detail=f"A task cannot depend on itself ('{body.id}')."
        )
    known = set(
        (
            await session.execute(
                select(Task.id).where(Task.project_id == project_id, Task.id.in_(wanted))
            )
        )
        .scalars()
        .all()
    )
    unknown = [task_id for task_id in wanted if task_id not in known]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"depends_on names no task in this project: {', '.join(unknown)}.",
        )


async def check_task_create(
    session: AsyncSession, project_id: str, body: TaskCreate
) -> List[SpecRequirement]:
    """Every refusal a create makes from its body, asked without writing anything.

    Returns the requirements `body` names, resolved. `create_job` asks this of each `initial_tasks`
    entry before it commits the job and loop (F414), so a refusal added to task creation belongs
    here, not after it in `create_task_for_actor`, or a loop seeded with that task is half-created
    again.
    """
    # Resolved before the task exists. A create that stored the task and then refused its
    # requirements would leave work on the board whose author believes it is linked.
    try:
        named = (
            await resolve_identifiers(
                session, project_id, body.requirement_ids, document_path=body.spec_document
            )
            if body.requirement_ids
            else []
        )
    except LinkRefusedError as refusal:
        raise HTTPException(status_code=422, detail=str(refusal)) from refusal
    # The insert's `IntegrityError` below stays the backstop for a race; this is the answer for an
    # id that was already taken when the caller asked.
    if body.id and await session.get(Task, body.id) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Task id '{body.id}' already exists",
        )
    await _check_prerequisites(session, project_id, body)
    # Only an open agent of the project holds a task (F642).
    if body.assignee:
        await agent_profiles.require_not_folded(session, project_id, body.assignee)
        refusal = await assignee_refusal(session, project_id, body.assignee)
        if refusal is not None:
            raise HTTPException(status_code=422, detail=refusal)
    # A read-only agent holds no task's work (F425). The dispatch refuses its turn regardless; this
    # says so where the task is being made, rather than at a turn nobody here started.
    if body.assignee and await is_read_only_agent(project_id, body.assignee, session):
        raise HTTPException(status_code=422, detail=read_only_work_sentence(body.assignee, body.id))
    for person in (body.builder, body.checker):
        if person:
            await agent_profiles.require_not_folded(session, project_id, person)
            refusal = await assignee_refusal(session, project_id, person)
            if refusal is not None:
                raise HTTPException(status_code=422, detail=refusal)
    return named


async def _tasks_to_wait(
    session: AsyncSession,
    project_id: str,
    precedes: Sequence[str],
    actor: Actor,
    body: TaskCreate,
) -> List[Task]:
    """The existing tasks *precedes* names, each one *actor* may make wait for a new task (FR-1).

    Refused before anything is written: an unknown task (422), or an actor who is not the current
    review round's checker of it (403). The new task's builder defaults to the first one's builder
    (FR-5)."""
    found: List[Task] = []
    for name in dict.fromkeys(precedes):
        task_id = await readable_ids.resolve(session, project_id, name)
        waiter = await session.get(Task, task_id)
        if waiter is None or waiter.project_id != project_id:
            raise HTTPException(
                status_code=422, detail=f"precedes names no task in this project: {name}."
            )
        refusal = await prerequisite_filer_refusal(session, waiter, actor)
        if refusal is not None:
            raise HTTPException(status_code=403, detail=refusal)
        found.append(waiter)
    if found and not body.builder:
        waiter = found[0]
        body.builder = (waiter.builder or "").strip() or await builder_profile(session, waiter)
    return found


async def create_task_for_actor(
    body: TaskCreate,
    *,
    project_id: str,
    assigner: Optional[str],
    created_by_run_id: Optional[str],
    actor: Actor,
    session: AsyncSession,
    record_addition: bool = True,
    before_commit: Optional[Callable[[Task], Awaitable[None]]] = None,
    precedes: Sequence[str] = (),
) -> TaskResponse:
    """Create a task as *actor*. *before_commit*, a Hub-internal caller's own staging (never a
    request's), runs on the new task before the task's commit, so what it writes lands in the same
    commit: the Hub's fix task records `merges_branch_tip` and its dedup event this way
    (`a-red-main-does-not-hold-the-night`).

    *precedes* names existing tasks that must wait for the new one
    (`a-task-that-cannot-move-waits-instead-of-being-rebuilt-and-re-reviewed`, FR-1): each gains it
    as a prerequisite, in the new task's own commit, and a started one stops (FR-2). Only the
    current review round's checker of each may name it, refused before anything is written; the
    new task is built by the waiting task's builder unless the request names one (FR-5)."""
    # Honor a client-supplied id when present so the MCP `create_task` tool
    # can return the same id the Hub stored. Falls back to a fresh short id
    # for clients that don't supply one (e.g. direct API users).
    # A lifecycle that can be entered anywhere is not a lifecycle (design D10). Without this, a
    # caller creates a task already `approved` and never transitions at all, so no rule about
    # transitions can reach it. This is the single `Task(` construction site, so one guard covers
    # both the operator route and the agent plane.
    guard_entry_status(body.status)

    if body.loop_id is not None:
        await _authorize_loop_task_creation(session, project_id, body.loop_id, actor, body)

    named = await check_task_create(session, project_id, body)
    waiting = await _tasks_to_wait(session, project_id, precedes, actor, body)

    # Which document this work is against, so an agent given the task can reach it. `spec_document`
    # only ever disambiguated `requirement_ids` before, and the column was written solely by
    # `spec_tasks.materialise` — so the turn context could name a document for a task a document
    # *declared* and for no other, and an agent that decomposed its own work got nothing.
    #
    # Falls back to the document the named requirements agree on, because a task tracing to one
    # document's requirements is against that document whether or not the caller said so. Where
    # they disagree, nothing is recorded: guessing which one the work is against is worse than
    # leaving the agent to ask.
    document_ids = {row.document_id for row in named if row.document_id}
    spec_document_id = next(iter(document_ids)) if len(document_ids) == 1 else None
    if not named and body.spec_document:
        # Named by path alone, a task is against that document just the same.
        from ... import spec_lifecycle

        against = await spec_lifecycle.get_document(session, project_id, body.spec_document)
        spec_document_id = against.id if against is not None else None
    from ... import builds

    refusal = await builds.own_checker_refusal(
        session,
        spec_document_id,
        builder=body.builder,
        assignee=body.assignee,
        checker=body.checker,
        project_id=project_id,
    )
    if refusal is not None:
        raise HTTPException(status_code=422, detail=refusal)

    task_id = body.id or f"task-{short_id()}"
    task = Task(
        id=task_id,
        readable_id=await readable_ids.mint(session, project_id, spec_document_id),
        project_id=project_id,
        title=body.title,
        description=body.description,
        status=body.status,
        priority=body.priority,
        assignee=body.assignee,
        assigner=assigner,
        builder=body.builder,
        checker=body.checker,
        requirements=body.requirements,
        acceptance_criteria=body.acceptance_criteria,
        deliverables=body.deliverables,
        notes=body.notes,
        created_by_run_id=created_by_run_id,
        spec_document_id=spec_document_id,
        loop_id=body.loop_id,
    )
    follow_up = None
    reopened_job = None
    if spec_document_id:
        # Against a document with a build: the task joins it, reopening it if it had finished, and
        # takes its people (`a-task-s-checks-and-merges-use-its-own-work...`, FR-7;
        # `follow-up-reopens-a-finished-build`). A task put in a named queue already has its driver.
        if body.loop_id is None:
            follow_up = await builds.follow_up(session, task, filer=assigner, checker=body.checker)
        else:
            await builds.join_running_build(session, task, checker=body.checker)
    session.add(task)
    if follow_up is not None and follow_up.reopened is not None:
        # Flushed first: a new flow adopts the document's open tasks, and this is one of them.
        from .spec import flow_for_reopened_build

        await session.flush()
        reopened_job = await flow_for_reopened_build(session, follow_up.reopened)
    if body.depends_on:
        # Written in the task's own commit, so a refusal cannot leave the task without its edges.
        # `check_task_create` already refused an unknown or own id, and a new task has no
        # dependents, so `add_dependency` can only answer ADDED or DUPLICATE here.
        await session.flush()
        known_edges: set = set()
        for prerequisite in body.depends_on:
            await task_dependency_writer.add_dependency(
                session, project_id, task_id, prerequisite, known_edges=known_edges
            )
    stopped: List[Task] = []
    if waiting:
        await session.flush()
        for waiter in waiting:
            outcome = await task_dependency_writer.add_dependency(
                session, project_id, waiter.id, task_id
            )
            if outcome == task_dependency_writer.CYCLE:
                who = waiter.readable_id or waiter.id
                await session.rollback()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"{who} cannot wait for the new task: the new task already waits on {who} "
                        f"(through depends_on {', '.join(body.depends_on or [])}), so the cycle "
                        f"{who} -> new task -> {who} would hold both forever. Nothing was created."
                    ),
                )
            if await stop_for_prerequisites(session, waiter, actor) is not None:
                stopped.append(waiter)
    if body.loop_id is not None and record_addition:
        # The entry rides the task's own commit (`a-loops-history-records-its-creation-and-queue-
        # additions` D4). `initial_tasks` passes `record_addition=False` and writes one entry for
        # all of its tasks (D1).
        await loop_history.record_tasks_added(
            session,
            project_id,
            body.loop_id,
            [(task_id, body.title)],
            by=(
                loop_history.by_agent(actor.agent or "", actor.run_id)
                if not actor.is_operator
                else loop_history.by_operator()
            ),
            source=loop_history.SOURCE_CREATE_TASK,
        )
    if before_commit is not None:
        await before_commit(task)
    try:
        await session.commit()
    except IntegrityError as e:
        # Another writer beat us to this id (extremely unlikely with an 8-hex
        # suffix, but possible across distributed CLI + Hub). Reject with 409
        # so the caller can decide whether to retry with a fresh id.
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Task id '{task_id}' already exists",
        ) from e
    link_actor = SpecActor(
        kind="agent" if created_by_run_id else "operator",
        name=assigner or "",
        run_id=created_by_run_id,
    )
    await link(session, task, named, actor=link_actor)
    # The free-text list is converted too, so an agent still filling `requirements` with
    # `"FR-8 — initialize-members"` gets real links instead of a string that resolves to nothing.
    # Never a refusal: a free-text field that starts rejecting values breaks every caller that was
    # using it as prose.
    await absorb_free_text(session, task, body.requirements, actor=link_actor)
    await session.commit()

    if reopened_job is not None:
        from .jobs import _hand_job_to_scheduler

        await _hand_job_to_scheduler(session, reopened_job.id, reopened_job)
    await sse_manager.broadcast(project_id, "task_created", {"id": task.id, "title": body.title})
    for waiter in stopped:
        await sse_manager.broadcast(
            project_id, "task_updated", {"id": waiter.id, "status": waiter.status}
        )
    if task.status == "assigned" and task.loop_id is None:
        # Created `assigned` outside any flow: started for its assignee now
        # (`a-red-main-does-not-hold-the-night`, FR-9). The rule decides; this only asks.
        from ... import assigned_task_start

        assigned_task_start.request(task.id, created_by_run_id)
    await persist_event(
        session,
        project_id,
        "task_created",
        {"id": task.id, "title": body.title},
        agent=body.assignee,
    )
    await session.refresh(task)
    heartbeats = await _latest_heartbeats_by_agent(
        session,
        project_id,
        {task.assignee} if task.assignee else set(),
    )
    responses = await _attach_requirements(
        session,
        [_task_response(task, heartbeats.get(task.assignee) if task.assignee else None)],
        project_id=project_id,
    )
    responses = await _attach_dependencies(session, responses, project_id=project_id)
    responses = await _attach_awaiting_answer(session, responses, project_id=project_id)
    responses = await _attach_proceeded_without_answer(session, responses, project_id=project_id)
    responses = await _attach_assignee_liveness(session, responses, project_id=project_id)
    if follow_up is not None and follow_up.note:
        responses[0].build_note = follow_up.note
    return responses[0]


@router.post("", response_model=TaskResponse, status_code=status.HTTP_201_CREATED)
async def create_task(
    body: TaskCreate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    return await create_task_for_actor(
        body,
        project_id=project_id,
        assigner=body.assigner,
        created_by_run_id=None,
        actor=operator(),
        session=session,
    )


@router.get("", response_model=TaskListResponse)
async def list_tasks(
    agent: Optional[str] = Query(None),
    task_status: Optional[str] = Query(None, alias="status"),
    spec_document_id: Optional[str] = Query(None),
    no_spec: bool = Query(False),
    exclude_archived_completed: bool = Query(False),
    loop_id: Optional[str] = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    # A screen's poll asks for the same page several times at once; while nothing is written in
    # between, they share one answer (`read_memo.PollReadMemoMiddleware`, HSB-8).
    filters = (agent, task_status, spec_document_id, no_spec, exclude_archived_completed, loop_id)
    return await _list_tasks_page(session, project_id, *filters, offset=offset, limit=limit)


async def _list_tasks_page(
    session: AsyncSession,
    project_id: str,
    agent: Optional[str],
    task_status: Optional[str],
    spec_document_id: Optional[str],
    no_spec: bool,
    exclude_archived_completed: bool,
    loop_id: Optional[str],
    *,
    offset: int,
    limit: int,
) -> TaskListResponse:
    q = select(Task).where(Task.project_id == project_id)
    if agent:
        q = q.where(Task.assignee == agent)
    if task_status:
        q = q.where(Task.status == task_status)
    if spec_document_id:
        q = q.where(Task.spec_document_id == spec_document_id)
    elif no_spec:
        # Exactly the hand-made tasks; a board scoped to "No spec" must not page them away.
        q = q.where(Task.spec_document_id.is_(None))
    elif loop_id:
        q = q.where(Task.loop_id == loop_id)
    elif exclude_archived_completed:
        archived_ids = select(SpecDocument.id).where(
            SpecDocument.project_id == project_id,
            SpecDocument.phase == spec_lifecycle.ARCHIVED,
        )
        # `Task.spec_document_id.in_(archived_ids)` alone evaluates to SQL NULL, not false, for a
        # row whose `spec_document_id` is NULL — and `~(NULL & ...)` is NULL too, which a WHERE
        # clause treats as "drop the row," excluding exactly the unlinked tasks this route must
        # never exclude. `.isnot(None)` is a real boolean (never NULL), so it short-circuits the
        # `&` to a real `False` for those rows before `in_()` is ever evaluated on them.
        q = q.where(
            ~(
                Task.spec_document_id.isnot(None)
                & Task.spec_document_id.in_(archived_ids)
                & Task.status.in_(TERMINAL_FOR_BINDING)
            )
        )
    # Counted from the same filtered query before it is paged, so `total` can never disagree with
    # what a caller would get by asking for every page (F202). `order_by` is applied after this
    # for the same reason a COUNT does not need one.
    total = await session.scalar(select(func.count()).select_from(q.subquery())) or 0

    q = q.order_by(Task.created_at).offset(offset).limit(limit)
    result = await session.execute(q)
    tasks = result.scalars().all()
    heartbeats = await _latest_heartbeats_by_agent(
        session,
        project_id,
        {task.assignee for task in tasks if task.assignee},
    )
    diverged = await _tasks_with_open_divergence(session, project_id, {task.id for task in tasks})
    integrations = await _latest_integrations_by_task(
        session, project_id, {task.id for task in tasks}
    )
    responses = await _attach_requirements(
        session,
        [
            _task_response(
                task,
                heartbeats.get(task.assignee) if task.assignee else None,
                has_open_divergence=task.id in diverged,
                latest_integration=integrations.get(task.id),
            )
            for task in tasks
        ],
        project_id=project_id,
    )
    responses = await _attach_dependencies(session, responses, project_id=project_id)
    responses = await _attach_awaiting_answer(session, responses, project_id=project_id)
    responses = await _attach_proceeded_without_answer(session, responses, project_id=project_id)
    rows = await _attach_assignee_liveness(session, responses, project_id=project_id)
    return TaskListResponse(tasks=rows, total=total, has_more=offset + len(rows) < total)


@router.get("/board")
async def task_board(
    spec_document_id: Optional[str] = Query(None),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """One document's tasks, and the edges between them, in a single call (task 7.3, design D9).

    Omitting `spec_document_id` returns the "no document" board — every hand-made task, which per
    D5 can never have an edge. `edges` is a flat list alongside `tasks` rather than only nested
    inside each task's `prerequisites`/`dependents` (already present via `_attach_dependencies`):
    a layout algorithm wants the graph's edge set once, not reconstructed by walking every card.

    Batched the same way `list_tasks` is — one query for the tasks, one for the edges among them,
    regardless of how many cards the document declared. Must not N+1 its way to a layout.
    """
    project_id, _ = project
    q = select(Task).where(Task.project_id == project_id)
    if spec_document_id:
        q = q.where(Task.spec_document_id == spec_document_id)
    else:
        q = q.where(Task.spec_document_id.is_(None))
    q = q.order_by(Task.created_at)
    tasks = (await session.execute(q)).scalars().all()
    task_ids = {task.id for task in tasks}
    heartbeats = await _latest_heartbeats_by_agent(
        session, project_id, {task.assignee for task in tasks if task.assignee}
    )
    diverged = await _tasks_with_open_divergence(session, project_id, task_ids)
    integrations = await _latest_integrations_by_task(session, project_id, task_ids)
    responses = await _attach_requirements(
        session,
        [
            _task_response(
                task,
                heartbeats.get(task.assignee) if task.assignee else None,
                has_open_divergence=task.id in diverged,
                latest_integration=integrations.get(task.id),
            )
            for task in tasks
        ],
        project_id=project_id,
    )
    responses = await _attach_dependencies(session, responses, project_id=project_id)
    responses = await _attach_awaiting_answer(session, responses, project_id=project_id)
    responses = await _attach_proceeded_without_answer(session, responses, project_id=project_id)
    responses = await _attach_assignee_liveness(session, responses, project_id=project_id)
    edges: List[dict] = []
    if task_ids:
        edge_rows = await session.execute(
            select(TaskDependency.task_id, TaskDependency.depends_on_task_id).where(
                TaskDependency.project_id == project_id,
                TaskDependency.task_id.in_(task_ids),
            )
        )
        edges = [
            {"task_id": task_id, "depends_on_task_id": depends_on_task_id}
            for task_id, depends_on_task_id in edge_rows
        ]
    return {
        "spec_document_id": spec_document_id,
        "tasks": responses,
        "edges": edges,
    }


@router.get("/boards")
async def task_boards(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """The picker: every board that has tasks, with outstanding counts (task 7.4, design D9).

    One row per `spec_document_id` that has ever had a task materialised against it, plus a
    standing `null`-keyed row for hand-made tasks (D9's "no document" board) when any exist.
    `outstanding` excludes only the two terminal statuses (`run_task_binding.TERMINAL_FOR_BINDING`)
    — a `rejected` task is resolved, not outstanding, even though it never reached `approved`.
    """
    project_id, _ = project
    rows = await session.execute(
        select(Task.spec_document_id, Task.status, Task.created_at, Task.updated).where(
            Task.project_id == project_id
        )
    )
    totals: dict[Optional[str], int] = {}
    outstanding: dict[Optional[str], int] = {}
    last_activity: dict[Optional[str], datetime] = {}
    for spec_document_id, task_status, created_at, updated in rows:
        totals[spec_document_id] = totals.get(spec_document_id, 0) + 1
        if task_status not in TERMINAL_FOR_BINDING:
            outstanding[spec_document_id] = outstanding.get(spec_document_id, 0) + 1
        # A task's activity is its creation or its last move, whichever is later.
        moved = max(created_at, updated)
        if spec_document_id not in last_activity or moved > last_activity[spec_document_id]:
            last_activity[spec_document_id] = moved

    document_ids = [doc_id for doc_id in totals if doc_id is not None]
    titles: dict[str, str] = {}
    tags: dict[str, str] = {}
    if document_ids:
        doc_rows = await session.execute(
            select(SpecDocument.id, SpecDocument.title).where(SpecDocument.id.in_(document_ids))
        )
        titles = dict(doc_rows.all())
        tags = await spec_tags.ensure_tags(session, project_id)
        await session.commit()

    boards = [
        {
            "spec_document_id": doc_id,
            "title": titles.get(doc_id) if doc_id is not None else None,
            "tag": tags.get(doc_id) if doc_id is not None else None,
            "total": total,
            "outstanding": outstanding.get(doc_id, 0),
            "last_activity": last_activity[doc_id].isoformat(),
        }
        for doc_id, total in totals.items()
    ]
    # Documents first, the one whose tasks moved most recently on top, so the picker opens on what
    # is being worked; the "no document" board last, as the overflow bucket D9 describes.
    boards.sort(key=lambda board: board["last_activity"], reverse=True)
    boards.sort(key=lambda board: board["spec_document_id"] is None)
    return {"boards": boards}


@router.get("/{task_id}/integrations")
async def task_integrations(
    task_id: OperatorTaskId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """What approving this task did to the repository, including the times it did nothing.

    "My approved work is not on main" needs an answer, and a skipped merge with a stated reason is
    that answer. Read-only: the record is append-only, and no route edits or removes one. Retrying
    appends a fresh attempt rather than revising a past one — see `retry_task_integration`.
    """
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project[0]:
        raise HTTPException(status_code=404, detail="Task not found")

    return await _integration_view(session, task_id)


@router.get("/{task_id}/integration-preview")
async def task_integration_preview(
    task_id: OperatorTaskId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """What approving this task *would* write, before the operator approves it (F9).

    Approving is the most consequential act in the product and the only one that changes the
    operator's repository: it merges (`merge --no-ff`) the commit named by each accepted piece of
    evidence into the project's main branch. Driven end to end on 2026-08-23, that worked exactly as designed —
    and nothing on the successful path ever said it was about to happen. The refusal path was
    already legible ("no accepted evidence names a commit"); the *write* was not.

    So this answers the same question the merge itself will ask, from the same source
    (`task_integration.merge_targets` and `Project.main_branch`), and the drawer states the answer
    beside the approve control. It also asks the gate's conflict question, through the gate's own
    `requirement_gate.merge_situation` and `task_integration.would_conflict` (F141): the gate
    refuses a commit that would not merge cleanly, and the operator should know that before
    pressing Approve, not only from a refusal nothing remembers. `git merge-tree --write-tree`
    changes no branch, working tree or index, so asking is safe; the answer is recomputed each
    time and never stored, so it cannot go stale after a rebase. This is still a sentence, not a
    second gate: the preview refuses nothing.

    This docstring used to also promise "no git subprocess", and that half is retired deliberately
    (design D5). A task on a loop that declares its work needs no evidence has its merge target on
    its own branch, not in the database, so a purely-database preview would report "nothing will
    merge" beside an approve button that merges — silent about the exact case this route exists to
    make legible. One `rev-parse` is not a gate.

    The extra cost is paid **only** where evidence does not govern the task, which is why the
    governance question is asked before the workspace is resolved: an ordinary task's drawer stays
    exactly as cheap as it was. And an unresolvable workspace is a *reason not to know* — no target
    and a stated reason, never a 500 — the same posture `requirement_gate.merge_situation` takes
    for the same preconditions.

    `will_attempt_merge` is false with a stated `reason` for the ordinary cases — a project with no main
    branch configured, a task whose evidence names no commit, and a task of its own that has no
    branch — because all of them are supported project shapes and none is an error.
    """
    project_id, _ = project
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")

    from ... import (
        generated_files,
        project_checks,
        project_workspace,
        requirement_gate,
        task_integration,
    )

    project_row = await session.get(Project, project_id)
    main_branch = project_row.main_branch if project_row else None

    governed = await task_integration.evidence_governs(session, task)
    empty_reason = (
        task_integration.NOTHING_TO_MERGE if governed else task_integration.NO_TASK_BRANCH
    )

    # Every git call below is wrapped: `task_integration._git` raises on a timeout or a missing
    # git, and not knowing is an answer here, a 500 is not (design D1, steps 1-2 and 5).
    targets: list = []
    already_merged: list = []
    conflicts: Optional[List[dict]] = None
    git_failed = False
    situation = None
    obstacle: Optional[str] = None
    on: Optional[str] = None
    try:
        situation = await requirement_gate.merge_situation(session, task)
        if situation is not None:
            targets = list(situation.will_merge)
            # F522: a target already reachable from the main tip merges nothing (the integration
            # records "already in <main>"), so it is not counted as what approval will merge.
            # The same question the checks gate asks (F518); unknown reachability is kept.
            tip = await asyncio.to_thread(
                project_checks.main_tip, situation.root, situation.main_branch
            )
            if tip:
                pending = set(
                    await asyncio.to_thread(
                        project_checks.unmerged,
                        situation.root,
                        tip,
                        [target.commit_sha for target in targets],
                    )
                )
                already_merged = [t for t in targets if t.commit_sha not in pending]
                targets = [t for t in targets if t.commit_sha in pending]
            conflicts = []
            # The gate's own exception: a conflict only in declared generated files is rebuilt
            # where the work lands, so approval is not refused for it (`generated_files`).
            generated = generated_files.settings_of(project_row)
            for target in targets:
                paths = await asyncio.to_thread(
                    task_integration.would_conflict,
                    situation.root,
                    target.commit_sha,
                    situation.main_branch,
                )
                if paths and not generated_files.rebuildable(generated, paths):
                    conflicts.append(
                        {
                            "commit_sha": target.commit_sha,
                            "source_branch": target.branch,
                            "paths": paths,
                        }
                    )
            if targets:
                # F715: integration's own checkout preconditions, asked the way approval will ask
                # them -- the Hub's own document writes exempt (F515) -- so "merges cleanly" is
                # never said over a checkout approval would skip.
                workspace = await project_workspace.resolve_project_workspace(session, project_id)
                hub_written = await hub_written_documents(session, workspace, project_id)
                obstacle = await asyncio.to_thread(
                    task_integration.checkout_obstacle,
                    situation.root,
                    situation.main_branch,
                    hub_written,
                )
                if obstacle is not None:
                    on = await asyncio.to_thread(task_integration.current_branch, situation.root)
    except Exception:  # noqa: BLE001 - a git failure is stated below, never a 500
        situation, conflicts, git_failed, obstacle = None, None, True, None

    if situation is None:
        # No conflict answer: list what approval would merge without the probe. Governed, the
        # database answers even after git failed; ungoverned, git is not asked a second time.
        if governed:
            targets = await task_integration.integration_targets(session, task)
        elif not git_failed:
            try:
                workspace = await project_workspace.resolve_project_workspace(session, project_id)
                targets = await task_integration.merge_targets(session, task, workspace.root)
            except Exception:  # noqa: BLE001 - see above
                targets, git_failed = [], True

    count = "one commit" if len(targets) == 1 else f"{len(targets)} commits"
    if not main_branch:
        reason = task_integration.NO_MAIN_BRANCH
    elif not targets and git_failed:
        reason = task_integration.GIT_UNANSWERED
    elif not targets and already_merged:
        count_merged = "its commit is" if len(already_merged) == 1 else "its commits are"
        reason = f"{count_merged} already in {main_branch}; approval merges nothing"
    elif not targets:
        # Before the conflict sentences: nothing to merge has no conflicts, and must not read as
        # "merges cleanly".
        reason = empty_reason
    elif conflicts:
        clauses = "; ".join(
            f"{', '.join(c['paths'])} in commit {c['commit_sha'][:12]} conflict with {main_branch}"
            for c in conflicts
        )
        reason = f"approval will be refused: {clauses}"
    elif obstacle == task_integration.CHECKOUT_DIRTY:
        reason = (
            f"approval will not merge {count} into {main_branch} as things stand: the project's "
            f"checkout has uncommitted changes to tracked files, so the merge would be recorded as "
            f"skipped — commit or stash them before approving"
        )
    elif obstacle is not None:
        reason = (
            f"approval will not merge {count} into {main_branch} as things stand: the project's "
            f"checkout is on {on or 'a detached HEAD'}, not {main_branch}, so the merge would be "
            f"recorded as skipped — switch to {main_branch} before approving"
        )
    elif conflicts == []:
        reason = f"approval will merge {count} into {main_branch}; it merges cleanly as of now"
    else:
        # F156: no conflict answer, so this cannot say the work *will* merge -- only that approval
        # will try. It answered `will_merge: true` for a task the gate then refused over that commit.
        reason = (
            f"approval will merge {count} into {main_branch}; whether it merges cleanly "
            f"is checked at approval, which refuses if it does not"
        )

    attempts = bool(main_branch and targets)
    return {
        "task_id": task.id,
        "main_branch": main_branch,
        "targets": [
            {"commit_sha": target.commit_sha, "source_branch": target.branch} for target in targets
        ],
        # What this route can know: whether approval will *attempt* a merge (F156). The old name,
        # `will_merge`, overstated it; retired in UI-1 with the drawer that read it.
        "will_attempt_merge": attempts,
        # What the gate's own probe answers now, per target that would not merge cleanly: `[]`
        # merges cleanly, null where the question could not be asked (F141).
        "conflicts": conflicts,
        "reason": reason,
    }


async def _integration_view(session: AsyncSession, task_id: str) -> dict:
    """The response both the read route and the retry route return.

    One shape, so the UI can render a retry's answer with the component it already has.
    """
    from ... import task_integration

    rows = await task_integration.history_for(session, task_id)
    return {
        "integrations": [
            {
                "id": row.id,
                "commit_sha": row.commit_sha,
                "source_branch": row.source_branch,
                "target_branch": row.target_branch,
                "outcome": row.outcome,
                "reason": row.reason,
                # Classified here rather than by matching the sentence in the browser (design D7).
                # One shape, both routes, as this docstring says — and the UI's own copy of one
                # reason constant is what this replaces.
                "retryable": task_integration.is_retryable(row.outcome, row.reason),
                "rode_along_commits": (
                    row.rode_along_commits.split(",") if row.rode_along_commits else []
                ),
                "mechanism": row.mechanism,
                "actor_kind": row.actor_kind,
                "actor": row.actor,
                "created_at": row.created_at.isoformat(),
            }
            for row in rows
        ]
    }


@router.get("/{task_id}/checks")
async def task_checks(
    task_id: OperatorTaskId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """This task's check runs, newest first (`approval-runs-the-projects-checks`), and its latest
    landing with its batch (`approved-work-merges-in-batches`, FR the-landing-is-visible): queued
    with its position, checking with the batch's elapsed and previous durations, held and on what,
    landed with the commit, or sent back with the failing output. Read-only."""
    from ... import landing_queue, project_checks
    from ...db.models import Project, TaskCheckRun

    task = await session.get(Task, task_id)
    if task is None or task.project_id != project[0]:
        raise HTTPException(status_code=404, detail="Task not found")
    runs = (
        (
            await session.execute(
                select(TaskCheckRun)
                .where(TaskCheckRun.task_id == task_id)
                .order_by(TaskCheckRun.started_at.desc(), TaskCheckRun.id.desc())
                .limit(10)
            )
        )
        .scalars()
        .all()
    )
    checks = project_checks.configured_checks(await session.get(Project, project[0]))
    return {
        "configured": bool(checks),
        # Whether any check runs before review, and the landing-only ones by name: those never
        # appear in a pre-review run's results, and are said as 'runs at landing' rather than left
        # out (`checks-know-their-phase-and-give-way-to-the-user`, FR-2).
        "before_review": any(c["phase"] != project_checks.PHASE_LANDING for c in checks),
        "at_landing": [c["name"] for c in checks if c["phase"] == project_checks.PHASE_LANDING],
        "running": project_checks.is_running(task_id),
        "runs": [project_checks.run_view(run) for run in runs],
        "landing": await landing_queue.view(session, task_id),
    }


class LandHeldRequest(RequestModel):
    """The operator's one reason for landing a batch held over failures main shares."""

    reason: str = Field(min_length=1, max_length=2000)


@router.post("/{task_id}/landing/land")
async def land_held_landing(
    task_id: OperatorTaskId,
    body: LandHeldRequest,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Land the batch this task's landing is held in, over failures that also fail on main, with
    one reason for the whole batch (`approved-work-merges-in-batches`, FR-7). Operator-only: the
    route sits on the project credential. 409 where the task's landing is not held."""
    from ... import landing_queue

    task = await session.get(Task, task_id)
    if task is None or task.project_id != project[0]:
        raise HTTPException(status_code=404, detail="Task not found")
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="A reason is required to land over checks.")
    landing = await landing_queue.latest_landing(session, task_id)
    if landing is None or landing.state != landing_queue.HELD or not landing.batch_id:
        raise HTTPException(
            status_code=409,
            detail=f"Task {task_id}'s landing is not held for the operator; nothing to land.",
        )
    batch_id = landing.batch_id
    await session.commit()
    if not await landing_queue.land_held_batch(batch_id, reason):
        raise HTTPException(
            status_code=409,
            detail="The batch could not be landed as it was checked (main moved); it is queued "
            "again and is checked on the new tip.",
        )
    await session.commit()
    await sse_manager.broadcast(project[0], "task_updated", {"id": task_id, "status": task.status})
    return {"task_id": task_id, "landing": await landing_queue.view(session, task_id)}


@router.post("/{task_id}/checks/run", status_code=202)
async def run_task_checks(
    task_id: OperatorTaskId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Run this task's checks again now, even over a current result -- the operator's lever after
    fixing what made them fail for reasons outside the work."""
    from ... import project_checks

    task = await session.get(Task, task_id)
    if task is None or task.project_id != project[0]:
        raise HTTPException(status_code=404, detail="Task not found")
    run_id = await project_checks.request_run(project[0], task_id, force=True)
    return {"run_id": run_id, "running": project_checks.is_running(task_id)}


@router.post("/{task_id}/integrations/retry")
async def retry_task_integration(
    task_id: OperatorTaskId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Attempt the merge again for an approved task whose work is not in the product.

    A skipped merge names something the operator then puts right — most often a main branch that was
    never chosen. Approving again cannot re-run it, because restating a status is a no-op, so
    without this the reason text asks for a remediation that accomplishes nothing.
    """
    project_id, _ = project
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")

    try:
        await retry_integration(session, task, operator())
    except TransitionRefusedError as exc:
        raise HTTPException(status_code=exc.http_status, detail=exc.detail) from exc
    await session.commit()
    # Through the landing queue: merged now without checks, queued for the next batch with them.
    from ... import landing_queue

    await landing_queue.settle(project_id)

    view = await _integration_view(session, task_id)
    # After the commit: `persist_event` commits, so an event emitted before it would publish a
    # merge that had not been written yet.
    await persist_event(
        session,
        project_id,
        "task_integration_retried",
        {
            "task_id": task_id,
            "outcomes": [row["outcome"] for row in view["integrations"]][-3:],
        },
    )
    await sse_manager.broadcast(project_id, "task_integration_retried", {"task_id": task_id})
    return view


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task(
    task_id: OperatorTaskId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Delete a task and what exists only for it (F532, `deletion.delete_task`).

    Operator-only: the route sits on the project credential, and an agent's task surface has no
    delete. Refused with 409 while a run bound to the task is in progress.
    """
    project_id, _ = project
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")
    title = task.title
    # F825: the tasks that waited on this one are free to start the moment it goes; name them
    # before the rows that say so are deleted.
    released = [
        {"id": dependent_id, "title": dependent_title}
        for dependent_id, dependent_title in (
            await session.execute(
                select(Task.id, Task.title)
                .join(TaskDependency, TaskDependency.task_id == Task.id)
                .where(
                    TaskDependency.project_id == project_id,
                    TaskDependency.depends_on_task_id == task_id,
                )
                .order_by(Task.created_at, Task.id)
            )
        ).all()
    ]
    try:
        await deletion.delete_task(session, task)
    except deletion.DeletionRefusedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail={"message": str(exc), "code": exc.code}
        ) from exc
    await persist_event(
        session,
        project_id,
        "task_deleted",
        {"id": task_id, "title": title, "released_dependents": released},
        commit=False,
    )
    # Announced once the delete has committed (F335), never before.
    defer_broadcast(session, project_id, "task_updated", {"id": task_id, "deleted": True})
    await session.commit()
    # F828: the rows are gone; now the checkout and branch the agent worked in. What held work is
    # kept and named in an event (the 204 has no body to carry it).
    try:
        workspace = await project_workspace.resolve_project_workspace(session, project_id)
        kept = deletion.discard_checkouts(workspace.root, [task_id])
    except Exception as exc:  # noqa: BLE001 - the delete has committed; this is only reported
        kept = [{"task_id": task_id, "error": str(exc)}]
    for entry in kept:
        # F836: the task is gone, so the event is the only place its title survives.
        await persist_event(
            session, project_id, "task_checkout_kept", {**entry, "title": title}, severity="warn"
        )
    return None


@router.get("/{task_id}", response_model=TaskResponse)
async def get_task(
    task_id: OperatorTaskId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")
    heartbeats = await _latest_heartbeats_by_agent(
        session,
        project_id,
        {task.assignee} if task.assignee else set(),
    )
    diverged = await _tasks_with_open_divergence(session, project_id, {task.id})
    integrations = await _latest_integrations_by_task(session, project_id, {task.id})
    responses = await _attach_requirements(
        session,
        [
            _task_response(
                task,
                heartbeats.get(task.assignee) if task.assignee else None,
                has_open_divergence=task.id in diverged,
                latest_integration=integrations.get(task.id),
            )
        ],
        project_id=project_id,
    )
    responses = await _attach_dependencies(session, responses, project_id=project_id)
    responses = await _attach_awaiting_answer(session, responses, project_id=project_id)
    responses = await _attach_proceeded_without_answer(session, responses, project_id=project_id)
    responses = await _attach_assignee_liveness(session, responses, project_id=project_id)
    return responses[0]


#: The moves whose notes are a reviewer's verdict.
_VERDICT_STATUSES = frozenset({"revision_needed", "approved", "rejected"})


def _verdict_text(notes) -> Optional[str]:
    """A task's notes as one line of text, for the evidence decision its verdict records.

    `notes` is free-form (a string from MCP, sometimes a list or an object from a script), so a
    string is taken as written and anything else is serialised rather than dropped.
    """
    if notes is None:
        return None
    if isinstance(notes, str):
        return notes.strip() or None
    import json

    return json.dumps(notes, ensure_ascii=False)[:2000]


#: The verdicts that send work back, and so decide its evidence piece by piece.
_SEND_BACK_STATUSES = ("revision_needed", "rejected")


async def _failing_pieces_for(
    session: AsyncSession, task: Task, body: TaskUpdate, actor: Actor, free: bool = False
) -> Optional[Dict[str, str]]:
    """The evidence a send-back names as failing, as `{evidence_id: reason}`; None for any other move.

    `each-piece-of-evidence-is-judged-on-its-own`. Refused, with nothing written: naming failing
    pieces while approving (approval accepts every awaiting piece, so the two contradict), naming
    them with any move but a send-back, a name that matches none of the pieces the verdict decides,
    and an agent's send-back that names none and gives no reason while it would hold evidence --
    a held piece then says nothing about why, and its author has nothing to fix. The operator is not
    refused that last: the app's status menu sends a status alone, and the hold records that the
    operator sent it back. The reason checks wait until the move is legal, so an impossible move is
    answered by the transition map rather than by a request for a reason (F201). Who may make the
    move at all is asked first: an author naming its own pieces is told it cannot judge its own
    work, not that its pieces are unknown (they are not the verdict's to decide).
    """
    from ... import requirement_evidence
    from ...task_transition_service import decide_move, evidence_actor

    named = [(piece.piece, piece.reason) for piece in body.failing_pieces or []]
    if (named or body.status in _SEND_BACK_STATUSES) and body.status and body.status != task.status:
        # The same read `apply_transition` makes first; it writes nothing.
        verdict = await decide_move(session, task, body.status, actor)
        if verdict.refusal is not None:
            raise verdict.refusal
    if named and body.status == "approved":
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    f"Approving {task.id} accepts every piece of its evidence awaiting a decision, "
                    f"so naming {', '.join(piece for piece, _ in named)} as failing contradicts "
                    "it. Send it back with revision_needed to reject those pieces, or approve "
                    "without failing_pieces."
                ),
                "code": "approval_names_failing_pieces",
            },
        )
    sending_back = (
        body.status in _SEND_BACK_STATUSES
        and body.status != task.status
        and (
            body.status in allowed_targets(task.status, actor.kind)
            or (free and body.status in free_targets(task.status))
        )
    )
    if named and body.status not in _SEND_BACK_STATUSES:
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    "failing_pieces goes with a send-back (status revision_needed or rejected): "
                    "it names the evidence that verdict rejects."
                ),
                "code": "failing_pieces_without_send_back",
            },
        )
    if not sending_back:
        return None
    deciding = evidence_actor(actor)
    failing: Dict[str, str] = {}
    if named:
        try:
            failing = await requirement_evidence.failing_pieces_of(
                session, task, actor=deciding, named=named
            )
        except requirement_evidence.EvidenceRefusedError as exc:
            raise HTTPException(
                status_code=exc.http_status or 422,
                detail={"message": str(exc), "code": exc.code},
            ) from exc
    if (
        body.status == "revision_needed"
        and not failing
        and not actor.is_operator
        and not _verdict_text(body.notes)
        and await requirement_evidence.verdict_pieces(
            session, task, actor=deciding, decision=requirement_evidence.REJECTED
        )
    ):
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    f"Sending {task.id} back names no failing piece and gives no reason, so its "
                    "evidence would be held with nothing to say why. Name the pieces that fail in "
                    "failing_pieces, each with its reason, or say in notes what must change (a "
                    "defect outside any requirement, a failing check)."
                ),
                "code": "send_back_needs_a_reason",
            },
        )
    return failing


def _is_send_back(task: Task, body: TaskUpdate, actor: Actor, free: bool) -> bool:
    """Whether *body* is a legal move of *task* to `revision_needed` for this actor."""
    return (
        body.status == "revision_needed"
        and body.status != task.status
        and (
            body.status in allowed_targets(task.status, actor.kind)
            or (free and body.status in free_targets(task.status))
        )
    )


def _send_back_side(
    task: Task, body: TaskUpdate, actor: Actor, free: bool = False
) -> Optional[str]:
    """Whose fault this send-back is, one of `FAULT_SIDES`, or None (`every-send-back-says-whose-
    fault-it-was`, FR-3/FR-6). Asked beside `_send_back_reason`, before any write: an agent's
    send-back without a side, or anyone's with an unknown one, is refused naming the five sides.
    The operator (and a move by hand) may name none; the side is then stored pending."""
    if not _is_send_back(task, body, actor, free):
        return None
    named = (body.fault_side or "").strip() or None
    sides = ", ".join(FAULT_SIDES)
    if named is not None and named not in FAULT_SIDES:
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    f"{named!r} is not a fault side. Name whose fault it is that {task.id} goes "
                    f"back (fault_side) as one of: {sides}. Nothing was changed."
                ),
                "code": "send_back_needs_a_side",
                "sides": list(FAULT_SIDES),
            },
        )
    if named is None and not (actor.is_operator or free):
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    f"Sending {task.id} back needs a fault side saying whose fault it is: one of "
                    f"{sides} (fault_side). work is the builder's change; spec, the "
                    "specification it built against; harness, the checks, tools or environment; "
                    "merge, a conflict with other work; paperwork, evidence or records only. "
                    "Nothing was changed; send it back again with fault_side."
                ),
                "code": "send_back_needs_a_side",
                "sides": list(FAULT_SIDES),
            },
        )
    return named


async def _pre_mortem_finding_for(
    session: AsyncSession, task: Task, body: TaskUpdate, actor: Actor, free: bool
) -> Optional[Dict[str, Any]]:
    """The send-back's answer to the pre-mortem, resolved before any write (`the-pre-mortem-is-
    grounded-in-this-project-s-past-failures` FR-8), or None when none is given (FR-9: not
    answered). Given with any move but a send-back it is refused 422
    `pre_mortem_finding_not_a_send_back`; a firing or finding the task's document does not hold is
    refused by `pre_mortem.resolve_named`. A send-back the map will refuse is left to the map."""
    if body.pre_mortem_finding is None:
        return None
    if body.status != "revision_needed" or body.status == task.status:
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    "pre_mortem_finding names the pre-mortem finding a send-back matches, so it "
                    f"is given only when sending {task.id} back (status revision_needed). Nothing "
                    "was changed."
                ),
                "code": "pre_mortem_finding_not_a_send_back",
            },
        )
    if not _is_send_back(task, body, actor, free):
        return None
    from ... import pre_mortem

    try:
        return await pre_mortem.resolve_named(session, task, body.pre_mortem_finding)
    except pre_mortem.AnswerRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail()) from exc


def _send_back_reason(
    task: Task,
    body: TaskUpdate,
    actor: Actor,
    failing_pieces: Optional[Dict[str, str]],
    free: bool = False,
) -> Tuple[Optional[str], Optional[str]]:
    """Why this move sends *task* back: `(reason_class, sentence)`, or `(None, None)` for any other
    move (FR-8/FR-9). Asked after `_failing_pieces_for`, so the move is already known to be legal and
    this actor's to make: an impossible move is answered by the map, not by a request for a class.

    The sentence is the verdict's notes, else the failing pieces' own reasons. An agent's send-back
    without a class from `SEND_BACK_CLASSES`, or with no sentence, is refused naming what is missing
    and nothing is written. The operator is not refused either: the app's status menu sends a status
    alone, and the row then reads as no reason recorded.
    """
    if not _is_send_back(task, body, actor, free):
        return None, None
    named = (body.reason_class or "").strip() or None
    classes = ", ".join(SEND_BACK_CLASSES)
    if named is not None and named not in SEND_BACK_CLASSES:
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    f"{named!r} is not a send-back class. Name why {task.id} goes back as one of: "
                    f"{classes}."
                ),
                "code": "send_back_class_unknown",
            },
        )
    sentence = _verdict_text(body.notes)
    if not sentence and failing_pieces:
        sentence = " ".join(reason for reason in failing_pieces.values() if reason) or None
    if actor.is_operator or free:
        return named, sentence
    if named is None:
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    f"Sending {task.id} back needs a reason class saying why: one of {classes} "
                    "(reason_class), with a sentence of reason in notes. Nothing was changed; send "
                    "it back again with both."
                ),
                "code": "send_back_needs_a_class",
                "classes": list(SEND_BACK_CLASSES),
            },
        )
    if not sentence:
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    f"Sending {task.id} back as {named} needs a sentence of reason: say in notes "
                    "what must change."
                ),
                "code": "send_back_needs_a_reason",
            },
        )
    return named, sentence


async def _run_may_write_notes(
    session: AsyncSession, task: Task, body: TaskUpdate, actor: Actor
) -> bool:
    """Whether an agent's run holds *task* closely enough to write its notes (F709).

    It does when its agent is the assignee, or when the run is bound to the task (a reviewer's run is
    bound to the task it inspects). Notes that ride a real status move are that move's statement —
    a claim's, or a reviewer's verdict, which becomes the evidence decision's reason — and the
    transition's own guards decide whether this run may make it, so they are not asked here.
    """
    if actor.is_operator or (task.assignee and task.assignee == actor.agent):
        return True
    if body.status is not None and body.status != task.status:
        return True
    run = await session.get(Run, actor.run_id) if actor.run_id else None
    return run is not None and run.task_id == task.id


async def update_task_for_actor(
    task_id: str,
    body: TaskUpdate,
    *,
    project_id: str,
    actor: Actor,
    session: AsyncSession,
) -> TaskResponse:
    """The single choke point both routes share, and therefore where the machine lives.

    `actor` is explicit rather than an `Optional[str]` run id whose absence meant "operator"
    (design D2): those are different claims, and only one of them is an authorisation.
    """
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")
    if body.loop_id is not None:
        # Task.loop_id is write-once, set only at creation (design D14,
        # 2026-08-18-a-loop-writes-its-own-queue). A loop's queue history has to be able to answer
        # what work it was ever given — `stop_when_queue_empties` depends on that history staying
        # accurate — and reassignment would break it. Checked before any other field is touched, so
        # a refused update leaves the task genuinely unchanged rather than half-applied.
        raise HTTPException(
            status_code=403,
            detail="A task's loop assignment is set at creation and cannot be changed afterwards.",
        )
    if body.contest_side is not None:
        # The builder contesting the side of the task's latest send-back (`every-send-back-says-
        # whose-fault-it-was` FR-7, D5), refused before anything else is touched; staged here and
        # committed with whatever else the request carries.
        from ... import send_back_classifier

        try:
            await send_back_classifier.contest(
                session,
                task,
                agent=None if actor.is_operator else actor.agent,
                run_id=actor.run_id,
                sentence=body.contest_side,
            )
        except send_back_classifier.SideChangeRefusedError as exc:
            raise HTTPException(
                status_code=exc.status, detail={"message": exc.message, "code": exc.code}
            ) from exc
        if body.model_fields_set <= {"contest_side"}:
            return await _commit_and_render(
                session, task, project_id=project_id, approval_report=[]
            )
    if (body.override_checks_reason or "").strip() and not actor.is_operator:
        # The operator's alone (`approval-runs-the-projects-checks` D7), and refused before any
        # field is touched, whatever status the request names.
        raise HTTPException(
            status_code=403,
            detail=(
                "Only the operator can approve over failing checks. Send the task back to its "
                "author with revision_needed instead."
            ),
        )
    if "title" in body.model_fields_set and not actor.is_operator:
        # The operator's statement, like the description (design D2,
        # the-operator-can-rename-a-task). Checked here, before any field is touched — not beside
        # the `description` write below, which runs after the transition and the assignee write,
        # where a refusal would rely on the uncommitted session being discarded rather than
        # genuinely leaving the task unchanged.
        raise HTTPException(
            status_code=403,
            detail="A task's title is the operator's to set. An agent cannot rename a task.",
        )
    if not actor.is_operator:
        _operator_only_fields = {
            field
            for field in ("assignee", "priority", "description")
            if field in body.model_fields_set
        }
        if _operator_only_fields:
            # Refused before any write (design D1/D2a, an-agent-updates-a-task-with-what-its-
            # tool-carries): who holds a task, its priority and its description are the operator's
            # to set — an agent unassigning or self-assigning a task is the bypass F366 names.
            raise HTTPException(
                status_code=403,
                detail=(
                    "An agent moves its task with status and notes, and links it to the "
                    "requirements it serves with requirement_ids; who holds a task, its priority "
                    "and its description are the operator's."
                ),
            )
        if body.notes is not None and not await _run_may_write_notes(session, task, body, actor):
            # F709: notes are the task's statement and become its verdict's evidence text
            # (`_verdict_text`), yet any run could overwrite them on a task it neither holds nor
            # works — the status guards only look at moves to in_progress/completed. Refused before
            # any write, like the operator-only fields above.
            raise HTTPException(
                status_code=403,
                detail=(
                    f"This run cannot write the notes of task {task.id}: it is assigned to "
                    f"{task.assignee or 'nobody'} and this run is not working it. An agent writes "
                    f"notes on the task it holds; to tell the holder something, send it a message."
                ),
            )
    # The verdict's failing pieces, resolved and refused before any write
    # (`each-piece-of-evidence-is-judged-on-its-own`).
    free = await is_free_mover(session, task, actor)
    failing_pieces = await _failing_pieces_for(session, task, body, actor, free)
    # Why it goes back, required of a reviewer (FR-9) and refused before any write.
    reason_class, send_back_reason = _send_back_reason(task, body, actor, failing_pieces, free)
    # Whose fault it is, required of a reviewer as the class is (FR-3), refused before any write.
    fault_side = _send_back_side(task, body, actor, free)
    # The pre-mortem finding it matches, or none (FR-8), refused before any write.
    pre_mortem_finding = await _pre_mortem_finding_for(session, task, body, actor, free)
    # Set only when this call performed a transition — `contract`'s report on approval reads off it
    # below. A no-op restatement of the current status returns `None` from `apply_transition`, which
    # carries no advisories the same way it carries no new transition row.
    approval_report: List[Any] = []
    withdrawn_reviews: List[Dict[str, str]] = []
    # What an agent's completion found when it waited for the fast checks, or `None`.
    completion_checks: Any = None
    completion_note: Optional[str] = None
    handed_over_blocker: Optional[str] = None
    # FR-6: clean overlaps the hand-in found with other tasks' work, for the completion's answer.
    sibling_overlaps: List[Dict[str, Any]] = []
    # **Before the transition, not after it** (finding F70). `_guard_reviewer_is_not_the_author`
    # refuses `-> under_review` while the task still names the agent that completed it, and
    # reassigning to a different reviewer in the same PATCH is the most natural way past it.
    # Applied afterwards, that one call was refused on the strength of an assignee the same
    # request was about to replace, and the operator had to make two.
    # Nothing between here and the transition reads the old value: `release_reason` and
    # `release_bindings_to` are about the task and its runs, not about who holds it.
    if "assignee" in body.model_fields_set:
        # `model_fields_set`, not `is not None` (finding F78). Reassigning is one way past the
        # guard immediately below; clearing the assignee to `None`, so the operator can land or
        # review the task themselves, is the other. Read as "None means leave it alone" the second
        # one could not be expressed at all: `assignee: null` was indistinguishable from an
        # omitted field, so the operator's PATCH came back
        # `200` with the author still in it and the guard refused them again. Omitting the field
        # still leaves the holder untouched, which is the half of the old reading that was right:
        # a PATCH about the priority must not unassign anybody. `""` arrives here as `None` --
        # the schema normalises it -- so the column never grows a second spelling of "nobody".
        #
        # A read-only agent may hold a task only as its reviewer (F425): handing a task to one in
        # the same PATCH that moves it to `under_review` is the review handover above, and stays.
        # Only an open agent takes a task (F642). Keeping the current holder is not a handover,
        # so a PATCH that repeats it is not refused for an agent archived since.
        if body.assignee and body.assignee != task.assignee:
            await agent_profiles.require_not_folded(session, project_id, body.assignee)
            refusal = await assignee_refusal(session, project_id, body.assignee)
            if refusal is not None:
                raise HTTPException(status_code=422, detail=refusal)
        if (
            body.assignee
            and (body.status or task.status) not in WITH_REVIEWER_STATUSES
            and await is_read_only_agent(project_id, body.assignee, session)
        ):
            raise HTTPException(
                status_code=422, detail=read_only_work_sentence(body.assignee, task.id)
            )
        task.assignee = body.assignee
    if body.status is not None:
        # Waiting on prerequisites, no run moves it (FR-1, FR-8); refused here, before a completion's
        # fast checks spend minutes on a move that cannot be made.
        waiting = (
            await prerequisite_wait_refusal(session, task, actor)
            if body.status != task.status
            else None
        )
        if waiting is not None:
            raise waiting
        if body.status == STATUS_BLOCKED and not actor.is_operator:
            # A block is observed, never asserted (design D3). An agent that could declare itself
            # waiting on a person could claim to be waiting on one it never asked — the one claim a
            # completion gate would most reward, and the reason `blocked` is also withheld from the
            # MCP `update_task` signature. The map permits the edge to a run because the *runtime*
            # takes it on the run's behalf; this is what stops the agent asking for it directly.
            raise HTTPException(
                status_code=403,
                detail=(
                    "A task is recorded as waiting on a person because AgentWeave saw the run end "
                    "with an unanswered blocking question, not because an agent said so. Use "
                    "ask_user to ask, and the task will be parked for you."
                ),
            )
        if (
            task.status == STATUS_BLOCKED
            and not actor.is_operator
            and body.status in allowed_targets(task.status, actor.kind)
        ):
            # The same rule as the guard above, read the other way.
            # `task-lifecycle-governance:445` forbids a task entering **or leaving** the waiting
            # status because an agent asserted that it should, and until this only entering was
            # enforced. `TRANSITIONS["blocked"]["in_progress"]` is open to a run because the
            # *runtime* takes that edge on the run's behalf when a wait actually ends; this is what
            # stops the agent asking for it directly.
            #
            # Latent until ask-time parking, and no longer: a task used to reach `blocked` only
            # once its asking run had ended, so the agent that could assert its way out was no
            # longer running. Now the agent that waits out its deadline is refused
            # `blocked -> completed` (the map withholds that edge) and finds `in_progress` in its
            # own tool surface — which would reproduce F60 with no `wait_ended_at` and no statement
            # on the task, bypassing everything the rest of this change records (design D10).
            #
            # Nothing legitimate is refused. The three real releases are the operator's answer and
            # their decline (both `operator()`-attributed, and neither reaches this route), and the
            # run's own expired-wait report (a runtime-origin transition, likewise not taken
            # here — spelled in prose because `test_only_the_binding_module_may_record_a_runtime_
            # transition` is a source scan and does not read comments differently from code). So the
            # message names all three: a 403 an agent cannot act on is a worse failure than the
            # move it refuses.
            #
            # Derived from `task.status` rather than `body.status`, and placed before
            # `apply_transition`, so nothing is staged when it refuses.
            #
            # Scoped to edges the map would otherwise permit, so the two refusals stay
            # distinguishable: `blocked -> completed` is a move that does not exist and stays the
            # map's 409, and this 403 means "the edge is real and you are not who takes it".
            raise HTTPException(
                status_code=403,
                detail=(
                    "A task waiting on a person is released when the wait actually ends — the "
                    "operator answers or declines the question, or your own wait for it expires "
                    "and ask_user reports that. An agent cannot move it out of 'blocked' by "
                    "asking to."
                ),
            )
        if body.status == "completed":
            # A conflicting hand-in is refused first (`SiblingConflictError`, FR-5); a clean
            # overlap with another task's work is named in the answer as information (FR-6).
            # The project's fast checks, on the work this completion hands to review, before the
            # completion is recorded (`checks-run-before-anyone-reviews`, D4). Here, with nothing
            # staged for a run actor (the operator-only fields are refused above, notes are written
            # below), so a wait of up to two minutes never holds the database's write lock. Raises
            # `ChecksFailedError` (409, with the checks' output) when one fails.
            completion_checks = await run_fast_checks_before_completion(
                session, task, actor, blocker=body.blocker, sibling_overlaps=sibling_overlaps
            )
            from ...project_checks import ChecksSkipped

            if isinstance(completion_checks, HandedOver):
                # FR-7: unchanged work handed to its checker naming a blocker; no check ran.
                handed_over_blocker = completion_checks.blocker
                completion_note, completion_checks = completion_checks.note, None
            elif isinstance(completion_checks, ChecksSkipped):
                # FR-2: a completion that records no check run says why on its history row.
                completion_note, completion_checks = completion_checks.note, None
        # Raises TransitionRefusedError — an illegal move, or one this actor may not make — which the
        # exception handler turns into 409/403. A refusal cannot leave a half-applied update behind:
        # the assignee written above is *staged*, not committed, and `get_session` closes the session
        # on the way out, which rolls the transaction back. (This comment used to say nothing had
        # been mutated at this point, which stopped being true when F70 moved the assignee write
        # above the transition — the guarantee is the same, the reason for it is not.)
        transition = await apply_transition(
            session,
            task,
            body.status,
            actor,
            override_checks_reason=body.override_checks_reason,
            # The verdict's notes are the reason its evidence decision records (vis-D4); a
            # send-back rejects only its failing pieces, each with its own reason, and holds the rest.
            verdict_reason=_verdict_text(body.notes),
            failing_pieces=failing_pieces,
            # An assignee the operator wrote in this same PATCH is who holds the rework (F743).
            holder_named="assignee" in body.model_fields_set,
            note=completion_note,
            reason_class=reason_class,
            reason=send_back_reason,
            fault_side=fault_side,
            pre_mortem_finding=pre_mortem_finding,
        )
        approval_report = list(getattr(transition, "reported_advisories", None) or [])
        # Every exit from the waiting status drops the text, whichever exit it was — released,
        # reassigned or abandoned. A reason outliving its block describes something that already
        # arrived.
        if body.status != STATUS_BLOCKED:
            release_reason(task)
        else:
            # R5's rule, asked here rather than in `TaskUpdate` (F201). An unexplained block is the
            # failure mode the status was introduced to fix, so it is still required — but it is
            # required *of a move the machine has just agreed to*. Asked during body parsing, it
            # answered "blocked_reason is required" to callers whose move did not exist, which
            # reads as "supply this and it will work" and hides the refusal that matters.
            if not (body.blocked_reason or "").strip():
                raise HTTPException(
                    status_code=422,
                    detail="blocked_reason is required when setting a task to blocked",
                )
            task.blocked_reason = body.blocked_reason
        # There is no more working to do at these, so anything that stayed bound would keep
        # attributing turns to a task the operator has already decided about — and put stalled
        # markers on work they approved (design D7). `release_bindings_to`, not the conversation
        # release it used to call: a turn already sitting in the inbound queue carries the same
        # claim and was not covered, so approving a task did not stop the turn queued against it
        # from arriving afterwards (F79).
        if body.status in TERMINAL_FOR_BINDING:
            withdrawn_reviews = await release_bindings_to(session, task)
        elif body.status == "revision_needed":
            # A review queued against the work being sent back would be refused the same way a
            # decided task's is; the next review is staffed for the revised work (F440).
            withdrawn_reviews = await withdraw_review_entries_for(session, task)
    if body.priority is not None:
        task.priority = body.priority
    if body.description is not None:
        task.description = body.description
    if "title" in body.model_fields_set:
        # A rename is not a transition (design D3): no `task_transitions` row, and the title is
        # not read as identity anywhere in the Hub, so nothing else needs to know it changed.
        task.title = body.title
    if body.notes is not None:
        task.notes = body.notes
        # FR-9, D3: a lesson pushed to this run and named in the notes it set counts as named; on a
        # verdict (a send-back, approval or rejection) the notes are the reviewer's verdict notes.
        from ... import context_pack

        await context_pack.note_named(
            session,
            project_id,
            actor.run_id,
            context_pack.VERDICT if body.status in _VERDICT_STATUSES else context_pack.TASK_NOTES,
            _verdict_text(body.notes),
        )
    if handed_over_blocker is not None and task.status == "completed":
        task.handover_blocker = handed_over_blocker
        said = body.notes if isinstance(body.notes, str) and body.notes.strip() else ""
        task.notes = (
            f"BLOCKER handed over by {actor.agent or 'the builder'}, its own changes unchanged "
            f"since it was sent back: {handed_over_blocker}"
            + (f" Its notes: {said}" if said else "")
        )
    if body.divergence_policy is not None or "escalation_agent" in body.model_fields_set:
        # The operator's, not the agent's. An agent able to set its own task's policy to `surface`
        # could disarm the check that exists to catch it dropping the work — the same reason no
        # agent-facing operation binds a run (`2026-08-10-run-task-binding`, design D2).
        if not actor.is_operator:
            raise HTTPException(
                status_code=403,
                detail=(
                    "How a dropped task is answered is the operator's setting. An agent cannot "
                    "change its own task's divergence policy or escalation agent."
                ),
            )
        if body.divergence_policy is not None:
            task.divergence_policy = body.divergence_policy
        if "escalation_agent" in body.model_fields_set:
            task.escalation_agent = body.escalation_agent
    if body.requirement_ids:
        try:
            named = await resolve_identifiers(
                session,
                project_id,
                body.requirement_ids,
                document_path=body.spec_document,
                own_document_id=task.spec_document_id,
            )
        except LinkRefusedError as refusal:
            raise HTTPException(status_code=422, detail=str(refusal)) from refusal
        await link(
            session,
            task,
            named,
            actor=SpecActor(
                kind="operator" if actor.is_operator else "agent",
                name=actor.agent or "",
                run_id=actor.run_id,
            ),
        )
    if "assignee" in body.model_fields_set and task.status == "assigned" and not task.loop_id:
        # A new holder of a task already `assigned` outside a flow is started too (FR-9); the rule
        # finds nothing to do where its turn is already queued.
        from ... import assigned_task_start

        assigned_task_start.start_after_commit(session, task.id, actor.run_id)
    task.updated = datetime.now(timezone.utc)
    # Kept as the materialised latest writer (D4 of the proposal's impact notes). The rules read the
    # append-only history instead; this stays for existing consumers and is not what governs.
    task.updated_by_run_id = actor.run_id
    rendered = await _commit_and_render(
        session,
        task,
        project_id=project_id,
        approval_report=approval_report,
        withdrawn_reviews=withdrawn_reviews,
    )
    if body.status == "completed" and rendered.status == "completed":
        # F1141: evidence that would only be found in review -- held, rejected, or naming an older
        # commit than the work handed over -- is named now, while its author can still act. Warns.
        from ...requirement_evidence import completion_warnings

        rendered.completion_warnings = await completion_warnings(session, task, actor.run_id)
        rendered.sibling_overlaps = sibling_overlaps
    if completion_checks is not None:
        # A run that decided a failure of the task's own while this completion committed -- past
        # the budget (D5), or a slow check failing between the fast prefix and this commit -- found
        # the task not yet `completed` and could not return it. Asked again now that it is;
        # `return_failed_work` acts only on the latest run, on this work, failed by the task.
        from ...project_checks import schedule_return

        schedule_return(task.id)
    return rendered


async def _commit_and_render(
    session: AsyncSession,
    task: Task,
    *,
    project_id: str,
    approval_report: List[Any],
    withdrawn_reviews: Optional[List[Dict[str, str]]] = None,
) -> TaskResponse:
    """Commit what the caller staged, announce it, and render the task.

    `withdrawn_reviews`: the review entries the verdict withdrew (F440), persisted with it and
    broadcast here, once it has committed, so the queue never shows a withdrawal that rolled back.

    Extracted so the landing action below shares it rather than growing a second copy — and the
    sharing is load-bearing rather than tidy: `apply_transition` does not commit, so this call
    **is** the transaction boundary that makes "a refused write leaves nothing half-applied" true
    for both callers. A second copy would be a second place for that to stop being true.
    """
    await session.commit()
    # What the commit queued lands now in a project without checks, and this answers with its
    # outcome; with checks the landing is queued and this answers at once
    # (`approved-work-merges-in-batches`). The checkout of a finished task is released here too.
    from ... import landing_queue

    await landing_queue.settle(project_id)
    await session.refresh(task)
    await sse_manager.broadcast(project_id, "task_updated", {"id": task.id, "status": task.status})
    for payload in withdrawn_reviews or ():
        await sse_manager.broadcast(project_id, "queue_entry_withdrawn", payload)
    await persist_event(
        session,
        project_id,
        "task_updated",
        {"id": task.id, "status": task.status},
        agent=task.assignee,
    )
    await session.refresh(task)
    heartbeats = await _latest_heartbeats_by_agent(
        session,
        project_id,
        {task.assignee} if task.assignee else set(),
    )
    diverged = await _tasks_with_open_divergence(session, project_id, {task.id})
    integrations = await _latest_integrations_by_task(session, project_id, {task.id})
    responses = await _attach_requirements(
        session,
        [
            _task_response(
                task,
                heartbeats.get(task.assignee) if task.assignee else None,
                has_open_divergence=task.id in diverged,
                latest_integration=integrations.get(task.id),
                approval_report=approval_report,
            )
        ],
        project_id=project_id,
    )
    responses = await _attach_dependencies(session, responses, project_id=project_id)
    responses = await _attach_awaiting_answer(session, responses, project_id=project_id)
    responses = await _attach_proceeded_without_answer(session, responses, project_id=project_id)
    responses = await _attach_assignee_liveness(session, responses, project_id=project_id)
    return responses[0]


@router.patch("/{task_id}", response_model=TaskResponse)
async def update_task(
    task_id: OperatorTaskId,
    body: TaskUpdate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    return await update_task_for_actor(
        task_id,
        body,
        project_id=project_id,
        actor=operator(),
        session=session,
    )


class ReassignRequest(RequestModel):
    agent: str = Field(min_length=1, max_length=64)


#: A task these hold is not worked yet, or nobody is working it: it returns to `assigned` first.
_REASSIGN_RETURNS_TO_ASSIGNED = ("pending", "in_progress", "blocked")


@router.post("/{task_id}/reassign", response_model=TaskResponse)
async def reassign_task(
    task_id: OperatorTaskId,
    body: ReassignRequest,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Give an open task to any open agent and start its turn, or say why not (F1114).

    Finished work goes to its new holder as a review, through the same hand-off the mender uses,
    which refuses its author. A task in a live flow is left for the flow's firing, asked for now;
    anywhere else nothing else would brief the holder, so the turn is queued here. A live run is
    refused for every status: giving away a task under a working run is what `apply_transition`
    refuses for a reset (FR-6), and an assignee write alone would pass that guard."""
    from ... import assigned_task_start, flow_advance, stalls
    from ...dependency_gate import evaluate as evaluate_dependencies
    from ...run_liveness import live_turn_for_task
    from .mender import hand_to_review

    project_id, _ = project
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    if task.status in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"{task.id} is {task.status}, so it has no next turn to give to anybody.",
        )
    agent = body.agent
    turn = await live_turn_for_task(session, task, acting_run_id=None)
    if turn is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{task.id} is not reassigned: {turn.agent}'s run {turn.run_id} is executing on "
                "it. Stop that run, or wait for it to end."
            ),
        )
    await agent_profiles.require_not_folded(session, project_id, agent)
    refusal = await assignee_refusal(session, project_id, agent)
    if refusal is not None:
        raise HTTPException(status_code=422, detail=refusal)
    holder = await session.scalar(
        select(Agent).where(Agent.project_id == project_id, Agent.name == agent)
    )
    if stalls.is_mender(holder):
        raise HTTPException(status_code=422, detail=f"{agent} mends stalls and holds no task.")
    if task.status not in ("completed", "under_review") and await is_read_only_agent(
        project_id, agent, session
    ):
        raise HTTPException(status_code=422, detail=read_only_work_sentence(agent, task.id))

    if task.status in ("completed", "under_review"):
        if task.status == "under_review":
            task.assignee = agent
        await hand_to_review(session, task, agent, origin="operator")
        next_turn = f"{agent}'s review turn is queued."
    else:
        if task.builder:
            task.builder = agent
        task.assignee = agent
        task.updated = datetime.now(timezone.utc)
        if task.status in _REASSIGN_RETURNS_TO_ASSIGNED:
            await apply_transition(session, task, "assigned", operator())
            assigned_task_start.forget_after_commit(session, task.id)
        live_flow = await flow_advance.is_live(session, task.loop_id)
        blocked = task.status == "assigned" and (await evaluate_dependencies(session, task)).refuses
        await session.commit()
        if live_flow:
            flow_advance.request(task.loop_id)
            next_turn = f"The flow's next firing briefs {agent}, as soon as {agent} is free."
        elif blocked:
            next_turn = (
                f"{agent} holds it, and no turn was started: its prerequisites are not finished."
            )
        else:
            next_turn = await assigned_task_start.start_for_new_holder(task.id)

    rendered = await _commit_and_render(session, task, project_id=project_id, approval_report=[])
    rendered.next_turn = next_turn
    return rendered


class NameCheckerRequest(RequestModel):
    agent: str = Field(min_length=1, max_length=64)


@router.post("/{task_id}/checker", response_model=TaskResponse)
async def name_checker(
    task_id: OperatorTaskId,
    body: NameCheckerRequest,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Name a different checker for a task, the remedy a `review_unstaffed` stall offers
    (`a-two-profile-build-cannot-deadlock-and-a-stall-says-so`, D5, FR-8).

    The build's people record the new checker for the task, so the flow's later reviews of it go to
    them too; finished work is handed to them for review now, through the mender's hand-off, which
    refuses an author of the work; and the task's open `review_unstaffed` stalls end, their cause
    removed. A checker who is not open, mends stalls, has no runner, or is the task's builder is
    refused before anything changes, naming why."""
    from ... import flow_advance, stalls
    from ...task_transition_service import builder_profile
    from .mender import hand_to_review

    project_id, _ = project
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found")
    if task.status in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"{task.display_id} is {task.status}, so there is nothing left to check.",
        )
    agent = body.agent.strip()
    await agent_profiles.require_not_folded(session, project_id, agent)
    refusal = await assignee_refusal(session, project_id, agent)
    if refusal is not None:
        raise HTTPException(status_code=422, detail=refusal)
    checker = await session.scalar(
        select(Agent).where(Agent.project_id == project_id, Agent.name == agent)
    )
    if stalls.is_mender(checker):
        raise HTTPException(status_code=422, detail=f"{agent} mends stalls and checks no task.")
    if checker is None or checker.runner_id is None:
        raise HTTPException(
            status_code=422,
            detail=f"{agent} has no runner bound, so it cannot check this task. Bind a "
            f"runner to {agent}, or name a different checker.",
        )
    builder = await builder_profile(session, task)
    if builder and builder.casefold() == agent.casefold():
        raise HTTPException(
            status_code=422,
            detail=f"{agent} is this task's builder, and a builder does not check its own "
            "task. Name a different checker, or review it yourself.",
        )
    if task.status == "completed":
        # An author of the work may not review it: asked before anything changes.
        from .agent_trigger import review_dispatch_refusal

        refused = await review_dispatch_refusal(session, task, reviewer=agent)
        if refused is not None:
            raise HTTPException(status_code=refused[0], detail=refused[1])
    if task.build_id:
        build = await session.get(Build, task.build_id)
        if build is not None and isinstance(build.people, dict):
            people = dict(build.people)
            tasks_map = dict(people.get("tasks") or {})
            key = task.spec_task_key or task.id
            entry = dict(tasks_map.get(key) or {})
            entry["checker"] = agent
            # The pool entry chosen for the old checker ran on its runner; the new one runs on its
            # own (`chosen_entry`).
            entry.pop("checker_entry", None)
            tasks_map[key] = entry
            people["tasks"] = tasks_map
            build.people = people
    task.updated = datetime.now(timezone.utc)
    if task.status == "completed":
        await session.commit()
        try:
            await hand_to_review(session, task, agent, origin="operator")
            next_turn = f"{agent} is {task.display_id}'s checker, and its review turn is queued."
        except HTTPException as exc:
            # The checker is named either way; the review waits for what the hand-off names.
            next_turn = (
                f"{agent} is {task.display_id}'s checker. Its review is not queued yet: "
                + (exc.detail if isinstance(exc.detail, str) else "the hand-off was refused.")
            )
    else:
        await session.commit()
        next_turn = f"{agent} is {task.display_id}'s checker from its next review."
    await stalls.end_review_stalls(session, task, f"The operator named {agent} as the checker.")
    if await flow_advance.is_live(session, task.loop_id):
        flow_advance.request(task.loop_id)
    await session.refresh(task)
    rendered = await _commit_and_render(session, task, project_id=project_id, approval_report=[])
    rendered.next_turn = next_turn
    return rendered


class LandRequest(RequestModel):
    """Land's optional body: the operator's reason to land over failing checks (F605)."""

    override_checks_reason: Optional[str] = Field(default=None, max_length=2000)


class CloseTasksRequest(RequestModel):
    """Close loose tasks without landing them here (`tasks-outside-a-flow-move-freely`, FR-7..FR-9)."""

    tasks: List[str] = Field(min_length=1, max_length=200)
    outcome: Literal["done_elsewhere", "cancelled"]
    # Done elsewhere: the task whose work is on main, or a commit on it -- one of the two.
    by_task: Optional[str] = None
    commit: Optional[str] = None
    # Cancelled: why, optionally.
    reason: Optional[str] = Field(default=None, max_length=1000)
    # Cancelling approved work sends it back first: whose fault that was, optionally (FR-6).
    fault_side: Optional[str] = Field(default=None, max_length=32)


@router.post("/close")
async def close_tasks(
    body: CloseTasksRequest,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Close one or several loose tasks, as done elsewhere or cancelled.

    A task that cannot close (in a flow, already closed, a turn running on it) is named in
    `refused` with its reason; the others still close. 409/422 when the request itself cannot be
    answered: no main branch, a named task that is not on main (`task_not_on_main`), a commit that
    is not (`commit_not_on_main`). Nothing changes on those.
    """
    project_id, _ = project
    workspace = None
    if body.outcome == "done_elsewhere":
        try:
            workspace = await project_workspace.resolve_project_workspace(session, project_id)
        except project_workspace.ProjectWorkspaceError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": f"Project workspace is unavailable: {exc}",
                    "code": "no_workspace",
                },
            ) from exc
    try:
        result = await loose_close.close_tasks(
            session,
            project_id,
            body.tasks,
            body.outcome,
            by_task=body.by_task,
            commit=body.commit,
            reason=body.reason,
            fault_side=body.fault_side,
            workspace=workspace,
        )
    except loose_close.CloseRefusedError as exc:
        raise HTTPException(
            status_code=exc.http_status, detail={"message": str(exc), "code": exc.code}
        ) from exc
    for entry in result["closed"]:
        defer_broadcast(
            session, project_id, "task_updated", {"id": entry["id"], "status": entry["status"]}
        )
    await session.commit()
    return result


@router.post("/{task_id}/land", response_model=TaskResponse)
async def land_task(
    task_id: OperatorTaskId,
    body: Optional[LandRequest] = None,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """One operator action carries completed work to `approved` (F163, design D6).

    Landing a loop's work is the only route by which it reaches the operator's main branch, and it
    cost three calls, two of which begin as refusals: the task is still held by the agent that
    completed it, and `completed` does not reach `approved` directly. Both refusals are correct.
    Neither is the operator's mistake.

    **`TRANSITIONS` is not widened.** Adding `completed -> approved` to the map would let every
    task in the product skip review with only a guard in the way. This composes the moves the map
    already grants the operator — `completed -> under_review` and `under_review -> approved`, both
    `_BOTH` in `task_transitions.py:134-141` — so each recorded history still describes a sequence
    that was legal one step at a time (`task-lifecycle-governance:117`). Each step goes through
    `apply_transition`, so each writes its own row (`:168`), and each is recorded **actor-caused**:
    `ORIGIN_RUNTIME` is for moves the runtime makes from something it observed, and the operator
    asked for all three of these, in one word instead of three.

    **Not restricted to a loop's tasks**, though a loop is what made the cost visible. The action
    grants no authority the operator does not already have on any task, so a restriction would be a
    rule about who may take a shortcut rather than about what is legal.

    **The gate is evaluated before anything is performed, and that is not what makes this safe**
    (design D7). It makes the *message* the one approval itself would have given, rather than a
    failure discovered two steps in — including the live-turn refusal, which is the whole of F162
    reached through this door. What makes a refusal leave nothing behind is the transaction:
    `apply_transition` stages, `_commit_and_render` commits, and any refusal raised by any step
    exits this handler with the session uncommitted, which `get_session` rolls back.

    Releasing the hold **first** is also what stops `_guard_reviewer_is_not_the_author` from ever
    refusing step two here: it returns immediately for a task nobody holds, which is that guard's
    own first permitted case — *"the operator taking a task off the agents' board to look at
    themselves"*, which is exactly what this action is.
    """
    project_id, _ = project
    # The operator's action, so `operator()` rather than an actor derived from the request. This
    # route is registered only on the operator API; an agent reaches `tasks` through
    # `update_task_for_actor`, which this deliberately does not extend.
    actor = operator()
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status != "completed":
        # Refused rather than adapted. A task already `under_review` has a one-call approval that
        # works, so the composition would add nothing but a cleared assignee — which, on a task a
        # reviewer holds, is the review being taken off them without saying so.
        raise HTTPException(
            status_code=409,
            detail=(
                f"Task {task_id} is {task.status!r}, and landing carries *completed* work to "
                f"'approved'. Move it to 'completed' first, or take the transition it needs "
                f"directly."
            ),
        )
    # Approval's own preconditions, asked here so the refusal is decided before the composition
    # starts moving. `acting_run_id` is None: the operator is not a run, so nothing is excluded from
    # the liveness check.
    #
    # **Measured: this is invisible from outside**, and the comment says so rather than claiming a
    # guarantee it does not provide. Delete these three lines and a gate-refused landing still
    # answers with the identical body — step three evaluates the same gate, raises the same error,
    # and the transaction rolls the staged `under_review` back. Every black-box assertion in
    # `test_one_action_lands_the_work.py` passes either way; only
    # `test_the_gate_is_decided_before_anything_is_attempted`, which observes the call sequence,
    # fails. What is bought is ordering, which matters the moment a fourth step or a non-gate
    # refusal joins the sequence — not the response, which the transaction already covers.
    # F605: the approval PATCH's override, in the one action that lands; operator-only by the route.
    override = ((body.override_checks_reason if body else None) or "").strip() or None
    # Asked before anything is written, every git answer kept for the approval below to read: the
    # move to `under_review` is this transaction's first write, and no git runs after it
    # (`approved-work-merges-in-batches`, D3).
    answers, refusal = await ask_approval_git_first(
        session, task, actor, override_checks_reason=override
    )
    if refusal.refuses:
        refusal.for_operator = True  # F731 (6): Land is the operator's door
        raise GateUnsatisfiedError(refusal)
    # Step one: the author's hold. `None` rather than the operator's name — the operator is not an
    # agent and `assignee` names agents.
    task.assignee = None
    await apply_transition(session, task, "under_review", actor)
    transition = await apply_transition(
        session, task, "approved", actor, override_checks_reason=override, git_answers=answers
    )
    approval_report = list(getattr(transition, "reported_advisories", None) or [])
    # The same two the PATCH route does after a terminal transition, for the same reasons: a reason
    # that outlived its block describes something that already arrived, and anything still bound
    # would keep attributing turns to a task the operator has decided about (F79).
    release_reason(task)
    withdrawn_reviews = await release_bindings_to(session, task)
    task.updated = datetime.now(timezone.utc)
    task.updated_by_run_id = actor.run_id
    return await _commit_and_render(
        session,
        task,
        project_id=project_id,
        approval_report=approval_report,
        withdrawn_reviews=withdrawn_reviews,
    )


def _transition_view(
    row,  # noqa: ANN001 - a `TaskTransition` row
    jobs: Optional[dict] = None,
    faults: Optional[dict] = None,
) -> dict:
    """One recorded move, in the words the table records it in.

    `sequence` is included because it, not `created_at`, is what orders the history: several
    transitions staged in one flush share a timestamp to the microsecond (`db/models.py`), and a
    record whose whole meaning is "this happened, then this" cannot be ordered by a tie.
    """
    return {
        "id": row.id,
        "sequence": row.sequence,
        "task_id": row.task_id,
        "from_status": row.from_status,
        "to_status": row.to_status,
        "actor_kind": row.actor_kind,
        "actor_agent": row.actor_agent,
        "run_id": row.run_id,
        "origin": row.origin,
        # The scheduled job behind an `origin == "job"` move, by name and kind: `"flow"` when its
        # loop draws from a specification document, else `"loop"`. `None` where the job is gone.
        "job_id": row.job_id,
        "job_name": (jobs or {}).get(row.job_id, (None, None))[0],
        "job_kind": (jobs or {}).get(row.job_id, (None, None))[1],
        # What governed the move: the rigor of each document the task serves and the coverage its
        # requirements held. Written on every gated transition and, until this route, readable by
        # nobody (F203).
        "policy_digest": row.policy_digest,
        # The build level that governed the move, or null outside a build (slice D).
        "level": row.level,
        # Why the operator approved over failing checks (`approval-runs-the-projects-checks`).
        "override_reason": row.override_reason,
        # Who overrode: the operator, or the Hub over failures not the task's (slice M).
        "override_by": row.override_by,
        # The operator action behind a move it made, and its commits (closing as already built).
        "note": row.note,
        # Why a send-back was made: its class and sentence (FR-8). Null on every other move.
        "reason_class": row.reason_class,
        "reason": row.reason,
        # Whose fault a send-back was, read from `send_back_faults` now (`every-send-back-says-
        # whose-fault-it-was`, FR-11, D6). Null on every other move, and on a send-back recorded
        # before the table existed that no backfill has labelled yet.
        "fault": (
            send_back_faults.view(faults[row.id])
            if row.to_status == "revision_needed" and faults and row.id in faults
            else None
        ),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.get("/{task_id}/story")
async def task_story(
    task_id: OperatorTaskId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Everything that happened to this task, oldest first, with a summary on top
    (`a-tasks-whole-story-is-in-its-drawer`, slice task-story of the visibility roadmap).

    One read for the drawer's timeline: transitions with override reasons, runs with model, duration
    and cost, evidence with its wording, output, diff pointer and every review, check runs, merges,
    divergences and the questions it waited on. 404 on an unknown task.
    """
    from ... import task_story as story_module

    project_id, _ = project
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")
    return await story_module.story_for(session, task)


@router.get("/{task_id}/moves")
async def task_moves(
    task_id: OperatorTaskId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """The moves the mover decision allows the operator on this task, now.

    `decide_move`'s own answer (`every-task-can-always-be-moved-on`, FR-8), so the board offers
    exactly what the Hub would not refuse: the map's `/transitions/allowed` says what the edges are,
    this says what this task, held as it is held, can actually do.
    """
    from ...task_transition_service import decide_move

    project_id, _ = project
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")
    actor = Actor(kind=ACTOR_OPERATOR)
    moves = []
    targets = set(allowed_targets(task.status, ACTOR_OPERATOR))
    if task.loop_id is None:
        # A loose task moves by hand: the free moves, each still put to the mover decision below.
        targets |= set(free_targets(task.status))
    if task.status == "completed" and task.build_id:
        # A level's own edge (slice D): at Fast, completed work is approved without a review.
        targets.add("approved")
    for target in sorted(targets):
        if (await decide_move(session, task, target, actor)).allowed:
            moves.append(target)
    reviewers: List[str] = []
    if task.status == "completed":
        # Review is entered by naming who reviews, so the menu offers it whenever somebody can: the
        # holder alone, as the author, is exactly the move the Hub refuses (2026-10-26).
        reviewers = await _reviewers_for(session, task, actor)
        if reviewers and "under_review" not in moves:
            moves = sorted([*moves, "under_review"])
    closes = await loose_close.offered_outcomes(session, task)
    return {
        "task_id": task.id,
        "status": task.status,
        "moves": moves,
        "reviewers": reviewers,
        # The ways a loose task can be closed, by the same refusals the close route applies, so
        # the drawer offers exactly what the Hub will do (`tasks-outside-a-flow-move-freely`, FR-10).
        "loose": task.loop_id is None,
        "closes": closes,
    }


async def _reviewers_for(session: AsyncSession, task: Task, actor: Actor) -> List[str]:
    """Every open agent the operator may hand this completed task to, by the mover decision itself.

    Each candidate is tried as the holder the way the PATCH does it (the assignee is written, then the
    move is decided), and the row is restored after, so the list is the decision's answer and not a
    second statement of the author rule.
    """
    from ...task_transition_service import decide_move

    names = (
        (
            await session.execute(
                select(Agent.name)
                .where(Agent.project_id == task.project_id, Agent.lifecycle != "archived")
                .order_by(Agent.name)
            )
        )
        .scalars()
        .all()
    )
    holder = task.assignee
    reviewers: List[str] = []
    try:
        with session.no_autoflush:
            for name in names:
                task.assignee = name
                if (await decide_move(session, task, "under_review", actor)).allowed:
                    reviewers.append(name)
    finally:
        task.assignee = holder
    return reviewers


@router.get("/{task_id}/transitions")
async def task_transitions(
    task_id: OperatorTaskId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Who moved this task, when, from what, and under which policy (F203).

    `task_transitions` has been append-only and complete since the transition machine shipped, and
    `history_for` existed to read it — with no route and no tool on top, so an operator who found a
    task somewhere unexpected had no way to ask, and this repository's own drives opened the sqlite
    file to answer it. Oldest first, which is the order the sequence records.

    404 on an unknown task rather than an empty list: "no history" and "no such task" are different
    answers, and a task that predates the table legitimately has the first.
    """
    project_id, _ = project
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")
    rows = await history_for(session, task_id)
    job_ids = {row.job_id for row in rows if row.job_id}
    jobs: dict = {}
    if job_ids:
        found = await session.execute(
            select(AIJob.id, AIJob.name, Loop.spec_document_id)
            .outerjoin(Loop, Loop.job_id == AIJob.id)
            .where(AIJob.id.in_(job_ids))
        )
        for job_id, name, spec_document_id in found.all():
            jobs[job_id] = (name, "flow" if spec_document_id else "loop")
    from ... import generated_files

    faults = await send_back_faults.rows_by_transition(
        session, (row.id for row in rows if row.to_status == "revision_needed")
    )
    return {
        "transitions": [_transition_view(row, jobs, faults) for row in rows],
        # The generated files the Hub rebuilt to merge this task's work, where, and how long the
        # command took (`generated_files`, FR-8): no move, so not a transition.
        "rebuilds": await generated_files.history(session, task_id),
    }


class SideOverrule(RequestModel):
    """The operator setting a send-back's side (`every-send-back-says-whose-fault-it-was` FR-7)."""

    side: str = Field(min_length=1, max_length=32)
    reason: Optional[str] = Field(default=None, max_length=2000)


@router.put("/{task_id}/send-backs/{transition_id}/side")
async def overrule_send_back_side(
    task_id: OperatorTaskId,
    transition_id: str,
    body: SideOverrule,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """The operator overrules the side of one send-back, settled or not, contested or not: a row
    decided by the operator, which is the send-back's side from now on. Answers its `fault` as task
    history shows it. 404 for a transition that is not a send-back of this task, 422 for an
    unknown side."""
    from ... import send_back_classifier

    project_id, _ = project
    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")
    try:
        fault = await send_back_classifier.overrule(
            session, project_id, task_id, transition_id, body.side.strip(), body.reason or ""
        )
    except send_back_classifier.SideChangeRefusedError as exc:
        raise HTTPException(
            status_code=exc.status, detail={"message": exc.message, "code": exc.code}
        ) from exc
    await sse_manager.broadcast(project_id, "task_updated", {"id": task.id, "status": task.status})
    return {"transition_id": transition_id, "fault": fault}


@router.get("/transitions/allowed")
async def allowed_transitions(
    project: Tuple[str, str] = Depends(get_project),
):
    """The operator's own view of the transition map (design D13).

    Served from the same declaration the service enforces, so the control cannot offer a move that
    is then refused, and the client never holds a second copy of the map. One fetch per session
    rather than one per card — a board of forty tasks in the same status has one answer, not forty.
    """
    return {"actor_kind": ACTOR_OPERATOR, "transitions": allowed_map_for(ACTOR_OPERATOR)}


@router.get("/divergences/recent")
async def recent_divergences(
    limit: int = Query(50, ge=1, le=500),
    open_only: bool = Query(False),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Runs that ended holding work nobody moved.

    A read of the record rather than of the SSE stream, because the operator needs to see what
    happened while they were not watching — which is the whole reason this is a table and not only
    a broadcast (design D10).

    Newest first, and `resolved_at` is included rather than filtered by default: "this was dropped
    and then picked up" is as worth seeing as "this is still dropped".
    """
    project_id, _ = project
    q = select(RunDivergence).where(RunDivergence.project_id == project_id)
    if open_only:
        q = q.where(RunDivergence.resolved_at.is_(None))
    q = q.order_by(RunDivergence.sequence.desc()).limit(limit)
    result = await session.execute(q)
    return [
        {
            "id": row.id,
            "run_id": row.run_id,
            "agent": row.agent,
            "task_id": row.task_id,
            "task_status_at_end": row.task_status_at_end,
            "run_exit_status": row.run_exit_status,
            "policy_applied": row.policy_applied,
            "outcome": row.outcome,
            "response_run_id": row.response_run_id,
            "previous_assignee": row.previous_assignee,
            "created_at": row.created_at,
            "resolved_at": row.resolved_at,
        }
        for row in result.scalars().all()
    ]


class DependencyRequest(RequestModel):
    """One edge, named by task ids.

    Ids rather than document keys: keys are the document's own vocabulary, minted by the agent that
    authored the decomposition, and an operator declaring an ordering between two cards is looking
    at ids. `spec_tasks` keeps its key resolution and hands the shared writer resolved ids exactly
    as this does.
    """

    depends_on: str = Field(max_length=64)


@router.post("/{task_id}/dependencies", status_code=status.HTTP_201_CREATED)
async def add_task_dependency(
    task_id: OperatorTaskId,
    body: DependencyRequest,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Declare that this task depends on another (F36).

    Until this existed, dependency rows were written in exactly one place — `spec_tasks.py`, reached
    only when an approved document carried `depends_on` keys. `TaskUpdate` refused the field with
    `422 extra_forbidden` and no route reached it, so an operator could not say "B needs A" about
    two tasks they had made, and `dependency_gate`, the Dependencies board tab, two tables and the
    `prerequisites`/`dependents` fields on every task response were reachable only if an agent
    happened to author the right keys. In the sweep the agent authored no ordering at all, so the
    graph came out empty and the gate was never exercisable.

    Refusals name what is wrong, following `refusal_detail`'s standard: an operator told only
    "invalid" tries the same thing again.
    """
    project_id, _ = project
    body.depends_on = await readable_ids.resolve(session, project_id, body.depends_on)
    outcome = await task_dependency_writer.add_dependency(
        session, project_id, task_id, body.depends_on
    )

    if outcome == task_dependency_writer.SELF:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="a task cannot depend on itself",
        )
    if outcome == task_dependency_writer.MISSING:
        # Name only the missing ones (F731): listing both ids sent the operator hunting for a task
        # that exists.
        present = set(
            (
                await session.execute(
                    select(Task.id).where(
                        Task.project_id == project_id, Task.id.in_([task_id, body.depends_on])
                    )
                )
            )
            .scalars()
            .all()
        )
        missing = [tid for tid in dict.fromkeys([task_id, body.depends_on]) if tid not in present]
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"no task {' or '.join(missing or [body.depends_on])} in this project; nothing "
                f"was declared"
            ),
        )
    if outcome == task_dependency_writer.CYCLE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"task {body.depends_on} already depends on {task_id}, directly or through others, "
                f"so this would make each wait on the other forever."
            ),
        )

    await session.commit()
    # `duplicate` is a 201 too. Declaring an edge that exists is a restatement of something already
    # true, not a conflict, and an operator who clicks twice has not made a mistake.
    return {"task_id": task_id, "depends_on": body.depends_on, "outcome": outcome}


@router.delete("/{task_id}/dependencies/{depends_on}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_task_dependency(
    task_id: OperatorTaskId,
    depends_on: OperatorPrerequisiteId,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Withdraw a declared dependency, so a wrong one is not permanent (the shape of F37).

    A 404 when there was no such edge, rather than a silent success: an operator removing an edge
    that is not there has misidentified something, and saying so is cheaper than letting them
    believe the graph changed.
    """
    project_id, _ = project
    removed = await task_dependency_writer.remove_dependency(
        session, project_id, task_id, depends_on
    )
    if not removed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"task {task_id} does not depend on {depends_on}",
        )
    await session.commit()
