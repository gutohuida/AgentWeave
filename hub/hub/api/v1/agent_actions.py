"""Least-privilege application API exposed to authenticated agent runs.

Capability routers are added here phase-by-phase. Keeping a distinct namespace makes it
impossible to accidentally apply the project-key dependency to an agent operation.
"""

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional, Sequence

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Security,
    status,
)
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import AliasChoices, BaseModel, Field, ValidationInfo, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ... import mcp_announce, readable_ids, run_liveness, run_waits, spec_reading
from ...agent_auth import AgentActor, get_agent_actor
from ...auth import bearer_scheme
from ...checkpoint_access import (
    AccessDeniedError,
    read_checkpoint,
    readable_checkpoints,
    recall_observation,
)
from ...conversations import conversation_id_for_run
from ...db.engine import async_session_factory, get_session
from ...db.models import Agent, CheckpointNote, Project, Question, Run, Task
from ...launchability import record_harness_mcp_status
from ...run_task_binding import (
    announce_block,
    block_task_for_question,
    record_wait_ended,
    release_block_for_expired_wait,
    wait_has_expired,
)
from ...schemas.common import RequestModel
from ...schemas.jobs import JobCreate, JobResponse, JobUpdate, check_stop_at
from ...schemas.messages import _MESSAGE_TYPES, MessageCreate, MessageResponse
from ...schemas.questions import QuestionCreate, QuestionOption, QuestionResponse
from ...schemas.spec import NamedTest, SpecDocumentCreate
from ...schemas.tasks import (
    _PRIORITIES,
    TaskCreate,
    TaskListResponse,
    TaskListWrittenResponse,
    TaskResponse,
    TaskUpdate,
    check_task_id,
    check_task_title,
)
from ...sse import sse_manager
from ...task_transitions import ENTRY_STATUSES, run_actor
from ...utils import persist_event, short_id
from .agent_trigger import effective_question_wait
from .agents import AgentRequest, _vault_search_subject, request_agent
from .jobs import archive_job, create_job, delete_job, run_job, update_job
from .messages import create_message_for_actor, message_response
from .questions import (
    announce_queued_answer,
    ask_question_for_actor,
    deliver_batch_if_complete,
    withdraw_delivery_read_in_run,
)
from .tasks import (
    create_task_for_actor,
    get_task,
    list_tasks,
    retry_task_integration,
    task_integrations,
    task_transitions,
    update_task_for_actor,
)
from .vault import PathsAdd as VaultPathsAdd

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent-actions", tags=["agent-actions"])


async def _agent_task_id(
    task_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
) -> str:
    """The stored id a path's task names, in the project the run's credential belongs to."""
    return await readable_ids.resolve(session, actor.project_id, task_id)


AgentTaskId = Annotated[str, Depends(_agent_task_id)]


class AgentMessageCreate(RequestModel):
    recipient: str = Field(max_length=64)
    subject: Optional[str] = Field(default=None, max_length=256)
    content: str = Field(max_length=10000)
    type: str = Field(default="message", max_length=64)
    task_id: Optional[str] = Field(default=None, max_length=128)
    # Which of the recipient's conversations to send into. Unset — which is the common case,
    # because a sending agent usually has no reason to know another agent's conversation ids —
    # means the recipient's open conversation bound to the sender's own (a new one, bound, if none
    # is), not their most recent one.
    #
    # `extra: "forbid"` below is why this field's absence was not a missing feature but a total
    # outage: `mcp_server.send_message` puts `conversation_id` in every body it builds, null
    # included, and a forbidden *key* is rejected regardless of its value. Every agent-to-agent
    # message failed 422, not only the ones naming a conversation.
    conversation_id: Optional[str] = Field(default=None, max_length=64)
    # D4: an explicit request for a fresh recipient thread, bypassing the usual binding. Refused
    # in combination with conversation_id — see MessageCreate for the shared behaviour.
    start_new_thread: bool = False

    @field_validator("type")
    @classmethod
    def validate_type(cls, value: str) -> str:
        if value not in _MESSAGE_TYPES:
            raise ValueError(f"type must be one of {_MESSAGE_TYPES}")
        return value


class AgentTaskCreate(RequestModel):
    id: Optional[str] = Field(default=None, max_length=64)
    title: str = Field(max_length=256)
    description: str = Field(default="", max_length=10000)
    status: str = Field(default="pending", max_length=64)
    priority: str = Field(default="medium", max_length=64)
    assignee: Optional[str] = Field(default=None, max_length=64)
    builder: Optional[str] = Field(default=None, max_length=64)
    checker: Optional[str] = Field(default=None, max_length=64)
    requirements: Optional[List[Any]] = None
    # The requirements this task serves, by identifier. Checked: an identifier the project does not
    # have is refused with the identifier named. Present here as well as on the operator's schema
    # because `agent-capability-plane` forbids the two surfaces from differing in what they accept.
    requirement_ids: Optional[List[str]] = None
    spec_document: Optional[str] = Field(default=None, max_length=255)
    acceptance_criteria: Optional[List[Any]] = None
    deliverables: Optional[List[Any]] = None
    notes: Optional[Any] = None
    # Adds this task directly to a loop's queue — gated in `create_task_for_actor` against the
    # loop's own `AIJob.agent`, or the operator (design D1/D7).
    loop_id: Optional[str] = Field(default=None, max_length=64)
    # The tasks this one waits on, by id. Checked in `check_task_create`, same as `TaskCreate`.
    depends_on: Optional[List[str]] = None
    # The existing tasks that must wait for this one (`a-task-that-cannot-move-waits-...`, FR-1).
    # Only the current review round's checker of each may name it, so the operator's schema has no
    # such field: their route for a dependency on an existing task is the dependencies route.
    precedes: Optional[List[str]] = Field(default=None, max_length=10)

    @field_validator("status")
    @classmethod
    def validate_status(cls, value: str) -> str:
        # Entry statuses only, matching `TaskCreate` — and matching MCP's `create_task`, which has
        # never exposed `status` at all. HTTP was the wider of the two, which
        # `agent-capability-plane` forbids; it is levelled by narrowing here rather than by
        # widening MCP, since widening would have propagated the hole instead of closing it.
        if value not in ENTRY_STATUSES:
            raise ValueError(f"a new task must start at one of {sorted(ENTRY_STATUSES)}")
        return value

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else check_task_id(value)

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        return check_task_title(value)

    @field_validator("priority")
    @classmethod
    def validate_priority(cls, value: str) -> str:
        if value not in _PRIORITIES:
            raise ValueError(f"priority must be one of {_PRIORITIES}")
        return value


class AgentQuestionCreate(RequestModel):
    question: str = Field(max_length=10000)
    blocking: bool = False
    # All required — see QuestionCreate. An agent that omits them is rejected before the Hub
    # stores anything, and retries with the structure rather than silently degrading.
    options: List[QuestionOption] = Field(min_length=2, max_length=8)
    header: str = Field(min_length=1, max_length=64)
    # F514: `multiSelect` is Claude Code's own AskUserQuestion spelling, and agents trained on it
    # send it. Accepted as an alias rather than refused, which cost a failed first call.
    multi_select: bool = Field(validation_alias=AliasChoices("multi_select", "multiSelect"))


class AgentQuestionBatchCreate(RequestModel):
    """Several questions asked in one call, answered in one sitting.

    Capped at 4 the way Claude Code's own `AskUserQuestion` is: past a handful, stepping through
    stops feeling like being asked something and starts feeling like filling in a form. The lower
    bound is 1, not 2 — a single question is the common case and must not need a different call.
    """

    questions: List[AgentQuestionCreate] = Field(min_length=1, max_length=4)
    blocking: bool = True


class AgentQuestionBatchResponse(BaseModel):
    batch_id: str
    questions: List[QuestionResponse]


class BoundAgentRequest(RequestModel):
    name: str = Field(min_length=1, max_length=32)
    template: str = Field(min_length=1, max_length=32)
    task: str = Field(min_length=1, max_length=100_000)


class AgentJobCreate(RequestModel):
    name: str = Field(max_length=256)
    agent: str = Field(max_length=64)
    message: str = Field(max_length=10000)
    cron: str = Field(max_length=128)
    session_mode: str = Field(default="new", max_length=64)
    enabled: bool = True
    # Mirrors `JobCreate`'s loop-opt-in fields (`2026-08-18-a-loop-writes-its-own-queue` design
    # D2). `create_governed_job` builds `JobCreate(**body.model_dump(), source="hub")` from this
    # schema, so a field present there but not here silently drops on the agent path — this is
    # what `create_loop` (MCP-only, `mcp_server.py`) posts through.
    purpose: Optional[str] = Field(default=None, max_length=4000)
    stop_at: Optional[datetime] = None
    stop_when_queue_empties: bool = False
    work_needs_evidence: Optional[bool] = None
    spec_document_id: Optional[str] = Field(default=None, max_length=255)
    initial_tasks: Optional[List[Dict[str, Any]]] = None

    @field_validator("session_mode")
    @classmethod
    def validate_session_mode(cls, value: str) -> str:
        if value not in ("new", "resume"):
            raise ValueError("session_mode must be 'new' or 'resume'")
        return value

    @field_validator("stop_at")
    @classmethod
    def validate_stop_at(cls, value: Optional[datetime]) -> Optional[datetime]:
        return check_stop_at(value)


@router.post("/messages", response_model=MessageResponse, status_code=status.HTTP_201_CREATED)
async def send_peer_message(
    body: AgentMessageCreate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    message = MessageCreate(
        sender=actor.agent,
        recipient=body.recipient,
        subject=body.subject,
        content=body.content,
        type=body.type,
        task_id=body.task_id,
        run_id=actor.run_id,
        conversation_id=body.conversation_id,
        start_new_thread=body.start_new_thread,
    )
    msg, held = await create_message_for_actor(
        message,
        project_id=actor.project_id,
        sender=actor.agent,
        run_id=actor.run_id,
        session=session,
    )
    return message_response(msg, held)


@router.post("/tasks", response_model=TaskResponse, status_code=status.HTTP_201_CREATED)
async def create_shared_task(
    body: AgentTaskCreate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    task = TaskCreate(**body.model_dump(exclude={"precedes"}), assigner=actor.agent)
    return await create_task_for_actor(
        task,
        project_id=actor.project_id,
        assigner=actor.agent,
        created_by_run_id=actor.run_id,
        actor=run_actor(actor.run_id, actor.agent),
        session=session,
        precedes=body.precedes or (),
    )


def _file_part(value: Optional[str]) -> str:
    """A filter value as a piece of a file name: letters, digits, `_` and `-`, or `all`."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", value)[:40] if value else "all"


@router.get("/tasks", response_model=TaskListResponse | TaskListWrittenResponse)
async def list_shared_tasks(
    agent: Optional[str] = Query(None),
    task_status: Optional[str] = Query(None, alias="status"),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    page = await list_tasks(
        agent=agent,
        task_status=task_status,
        spec_document_id=None,
        # F1120: every Query parameter is passed. One left out keeps its `Query(...)` default, an
        # object that is truthy, so an omitted `no_spec` listed only the tasks with no spec.
        no_spec=False,
        exclude_archived_completed=False,
        loop_id=None,
        offset=offset,
        limit=limit,
        project=(actor.project_id, actor.project_id),
        session=session,
    )
    tasks = [task.model_dump(mode="json") for task in page.tasks]
    if len(json.dumps({"tasks": tasks, "total": page.total, "has_more": page.has_more})) <= (
        spec_reading.READ_BUDGET_CHARS
    ):
        return page
    # F523: a board's page outgrows one tool result (the spill file lies outside the workspace, where
    # the guard refuses it), so it goes into a file in the agent's own workspace, as a large
    # specification read does (`a-specification-is-read-in-results-that-fit` D7).
    run = await session.get(Run, actor.run_id)
    if run is not None and run.workspace_dir:
        name = f"tasks.{_file_part(agent)}.{_file_part(task_status)}.{offset}.md"
        written = await asyncio.to_thread(
            spec_reading.write_text,
            spec_reading.render_tasks(tasks),
            run.workspace_dir,
            name=name,
        )
        if written is not None:
            relative, absolute, lines, chars = written
            return TaskListWrittenResponse(
                total=page.total,
                has_more=page.has_more,
                count=len(tasks),
                task_ids=[task["id"] for task in tasks],
                written_to=relative,
                written_to_absolute=absolute,
                lines=lines,
                characters=chars,
                read_with=(
                    f"This page of {len(tasks)} tasks is too large for one tool result, so all of it "
                    f"is in {relative} in your workspace ({lines} lines). Open it with your "
                    "file-reading tool, a part at a time if your tool limits how much it shows. It "
                    "is rewritten on every read of this page."
                ),
            )
    # Nowhere to write: the longest prefix that fits (at least one task), and `has_more` says the
    # rest is still there, to be asked for with `offset`.
    kept = len(tasks)
    while kept > 1 and len(json.dumps({"tasks": tasks[:kept], "total": 0, "has_more": True})) > (
        spec_reading.READ_BUDGET_CHARS
    ):
        kept -= 1
    return TaskListResponse(
        tasks=page.tasks[:kept], total=page.total, has_more=offset + kept < page.total
    )


@router.get("/tasks/{task_id}", response_model=TaskResponse)
async def get_shared_task(
    task_id: AgentTaskId,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    return await get_task(
        task_id,
        project=(actor.project_id, actor.project_id),
        session=session,
    )


@router.patch("/tasks/{task_id}", response_model=TaskResponse)
async def update_shared_task(
    task_id: AgentTaskId,
    body: TaskUpdate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    return await update_task_for_actor(
        task_id,
        body,
        project_id=actor.project_id,
        actor=run_actor(actor.run_id, actor.agent),
        session=session,
    )


class HandOutRequest(RequestModel):
    """The lead handing a task of its build to an agent (`a-build-has-a-driver-a-level-and-its-
    people`, FR-5)."""

    agent: str = Field(min_length=1, max_length=32)
    review: bool = False


@router.post("/tasks/{task_id}/hand-out")
async def hand_out_shared_task(
    task_id: AgentTaskId,
    body: HandOutRequest,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Hand *task_id* to `agent` to build it, or (`review`) to review it, and queue that agent's
    turn bound to the task. Answered only for the lead of the task's running lead-driven build
    (403 otherwise), and only for an agent in the build's builders or reviewer pool (409)."""
    from ... import builds
    from ...turn_scheduler import schedule_accepted

    try:
        task, build, entry_id = await builds.hand_out(
            session,
            caller=actor.agent,
            project_id=actor.project_id,
            task_id=task_id,
            agent=body.agent,
            review=body.review,
            run_id=actor.run_id,
        )
    except builds.HandOutRefused as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    result = {
        "task_id": task.id,
        "agent": body.agent,
        "review": body.review,
        "build_id": build.id,
        "queue_entry_id": entry_id,
    }
    await session.commit()
    await schedule_accepted(actor.project_id, body.agent)
    return result


@router.get("/tasks/{task_id}/integrations")
async def read_shared_task_integrations(
    task_id: AgentTaskId,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """What approving this task did to the repository, for the agent that has to act on it.

    Offered alongside the retry below rather than after it: an agent that can retry but cannot read
    the outcome is retrying blind, and would have no way to tell a merge from a fifth skip.
    """
    return await task_integrations(
        task_id,
        project=(actor.project_id, actor.project_id),
        session=session,
    )


@router.get("/tasks/{task_id}/transitions")
async def read_shared_task_transitions(
    task_id: AgentTaskId,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Who moved this task, when, and from what (F203).

    An agent picking up work someone else touched has the same question the operator does, and
    author/reviewer separation is decided from these rows — so a reviewer asking "who completed
    this?" reads the record rather than guessing from the task's single mutable `updated_by_run_id`.
    """
    return await task_transitions(
        task_id,
        project=(actor.project_id, actor.project_id),
        session=session,
    )


@router.post("/tasks/{task_id}/integrations/retry")
async def retry_shared_task_integration(
    task_id: AgentTaskId,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Attempt the merge again for an approved task whose work is not in the product.

    Reachable by an agent because one skip reason — nothing accepted names a commit — is one an
    agent can genuinely clear, by having a granted peer accept its evidence.
    """
    return await retry_task_integration(
        task_id,
        project=(actor.project_id, actor.project_id),
        session=session,
    )


# The caps on `submit_checkpoint_notes`. `mcp_server.py` restates them in the tool's description
# (it may import nothing from the Hub), and `test_checkpoint_notes.py` checks the two agree.
NOTE_INTENT_MAX_CHARS = 1500
NOTE_LIST_MAX_ENTRIES = 8
NOTE_ENTRY_MAX_CHARS = 400


class AgentCheckpointNotes(RequestModel):
    """What the agent knows that the record does not.

    Capped near the 1-2k tokens Anthropic recommends for distillation. The caps are not
    incidental: notes are one input to a checkpoint the Hub is otherwise authoritative for, and an
    agent allowed to write an essay here would be writing the checkpoint by the back door — which
    is exactly the arrangement this change replaces.
    """

    intent: str = Field(max_length=NOTE_INTENT_MAX_CHARS)
    suspicions: List[str] = Field(default_factory=list, max_length=NOTE_LIST_MAX_ENTRIES)
    warnings: List[str] = Field(default_factory=list, max_length=NOTE_LIST_MAX_ENTRIES)

    @field_validator("suspicions", "warnings")
    @classmethod
    def cap_entries(cls, value: List[str], info: ValidationInfo) -> List[str]:
        # F1143: an entry a little over the cap is split, never a reason to lose the notes (one
        # 437-character entry cost two runs their notes entirely). The list is still bounded: its
        # whole text may not exceed what its entries could hold (F364 names the overshoot).
        budget = NOTE_LIST_MAX_ENTRIES * NOTE_ENTRY_MAX_CHARS
        total = sum(len(entry) for entry in value)
        if total > budget:
            raise ValueError(
                f"{info.field_name} is {total} characters in all, {total - budget} over the "
                f"{budget} its {NOTE_LIST_MAX_ENTRIES} entries of {NOTE_ENTRY_MAX_CHARS} may hold; "
                "shorten it"
            )
        return [piece for entry in value for piece in _split_note_entry(entry)]


def _split_note_entry(entry: str) -> List[str]:
    """`entry` as pieces of at most `NOTE_ENTRY_MAX_CHARS`, broken at a space where there is one."""
    pieces: List[str] = []
    rest = entry
    while len(rest) > NOTE_ENTRY_MAX_CHARS:
        cut = rest.rfind(" ", 0, NOTE_ENTRY_MAX_CHARS + 1)
        if cut <= 0:
            cut = NOTE_ENTRY_MAX_CHARS
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest or not pieces:
        pieces.append(rest)
    return pieces


@router.post("/checkpoint-notes", status_code=status.HTTP_201_CREATED)
async def submit_checkpoint_notes(
    body: AgentCheckpointNotes,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Record the agent's notes for the next checkpoint of its current conversation.

    Refused outside a conversation: notes are consumed by that conversation's next checkpoint, so
    a note with nowhere to land is better rejected loudly than stored where nothing will read it.
    """
    conversation_id = await conversation_id_for_run(session, actor.run_id)
    if not conversation_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This run is not attached to a conversation, so notes have nowhere to land.",
        )

    note = CheckpointNote(
        id=f"note-{short_id()}",
        project_id=actor.project_id,
        conversation_id=conversation_id,
        agent=actor.agent,
        run_id=actor.run_id,
        intent=body.intent,
        suspicions=list(body.suspicions),
        warnings=list(body.warnings),
    )
    session.add(note)
    # A lesson this run was pushed and names here counts as named (`each-task-s-briefing-carries-
    # the-few-items-that-matter`, FR-9, D3).
    from ... import context_pack

    await context_pack.note_named(
        session,
        actor.project_id,
        actor.run_id,
        context_pack.CHECKPOINT_NOTES,
        "\n".join([body.intent, *body.suspicions, *body.warnings]),
    )
    await session.commit()
    await persist_event(
        session,
        actor.project_id,
        "checkpoint_notes_submitted",
        {"note_id": note.id, "conversation_id": conversation_id, "agent": actor.agent},
        agent=actor.agent,
    )
    return {"id": note.id, "conversation_id": conversation_id, "recorded": True}


@router.get("/checkpoints")
async def list_readable_checkpoints(
    agent: Optional[str] = None,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """The checkpoints this run's agent may open, newest first.

    Identity from the run's minted credential, like everything else in this namespace, so `agent`
    narrows the answer and can never widen it.
    """
    return await readable_checkpoints(session, actor.agent, actor.project_id, agent=agent)


@router.get("/checkpoints/{checkpoint_id}")
async def get_readable_checkpoint(
    checkpoint_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """One checkpoint, rendered as a successor receives it, if this agent may read it."""
    try:
        return await read_checkpoint(session, actor.agent, actor.project_id, checkpoint_id)
    except AccessDeniedError as exc:
        # 404 for the same reason `recall` answers 404: a refusal that is distinguishable from
        # absence is itself a disclosure that the record exists.
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/vault/map")
async def read_vault_map(
    cursor: Optional[str] = None,
    kind: Optional[str] = None,
    type: Optional[str] = None,  # noqa: A002 -- the filter's own name
    since: Optional[str] = None,
    source: Optional[str] = None,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """A page of the project's knowledge vault map, in a fixed order (sources newest first, each
    followed by the facts citing it, newest first; reads never change it): at most 50
    entries, `total` under the filters, and `next_cursor` for the next page (null on the last; a call with no arguments answers the first page). 400 for a filter or cursor that
    is not one (`agents-can-search-and-navigate-the-vault` FR-5).

    Read-only. The one vault route here that writes is `POST /vault/reports`, and it writes only a
    report: what an agent says is wrong, for the manager to look into
    (`a-working-agent-tells-the-manager-an-entry-is-wrong`). Knowledge itself is written by the
    operator and the manager.
    """
    from ... import vault, vault_access
    from . import vault as vault_routes

    root, private = await vault_routes.roots(session, actor.project_id)
    # Paged in the map's own order, which no read changes; only the page is given its counts, so
    # a vault_read between two pages cannot move an entry across a cursor.
    # Only promoted lessons, as the agents' search answers by default (FR-12 of
    # `lessons-are-items-with-a-trigger-scope-and-life-cycle`); the operator's map shows them all.
    whole = await asyncio.to_thread(vault.build_map, root, private, promoted_lessons_only=True)
    try:
        page = vault.page_map(
            whole, cursor=cursor, kind=kind, type=type, since=since, source=source
        )
    except vault.VaultError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    counts = await vault_access.counts_for(session, actor.project_id)
    readers = await vault_access.readers_for(session, actor.project_id)
    page["entries"] = [
        vault_access.annotate(e, counts.get(e["id"]), readers.get(e["id"])) for e in page["entries"]
    ]
    return page


@router.get("/vault/facts/{fact_id}/uses")
async def read_vault_fact_uses(
    fact_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """The requirements citing one fact: `{fact, requirements: [{document, identifier, statement}]}`,
    empty for a fact no requirement cites; 404 for an unknown fact
    (`agents-can-search-and-navigate-the-vault` FR-6). Read-only."""
    from ... import vault, vault_spec_check
    from . import vault as vault_routes

    root, private = await vault_routes.roots(session, actor.project_id)
    entry = await asyncio.to_thread(vault.read_entry, root, private, fact_id, 0)
    if entry is None or entry.get("kind") != "fact":
        raise HTTPException(status_code=404, detail=f"No fact '{fact_id}'")
    workspace = await vault_routes.project_workspace.resolve_project_workspace(
        session, actor.project_id
    )
    listed = [
        (d.path, d.title or "")
        for d in await vault_routes.spec_lifecycle.list_documents(session, actor.project_id)
    ]
    documents, _unreadable = await asyncio.to_thread(
        vault_spec_check.read_documents, workspace, sorted(listed)
    )
    found = vault_spec_check.fact_uses(documents, {}, lambda: set())
    citations = next((u["citations"] for u in found if u["fact"] == fact_id), [])
    return {
        "fact": fact_id,
        "requirements": [
            {"document": c["document"], "identifier": c["requirement"], "statement": c["statement"]}
            for c in citations
        ],
    }


@router.get("/vault/search-entries")
async def search_vault_entries(
    query: str = Query(...),
    kind: Optional[str] = None,
    type: Optional[str] = None,  # noqa: A002 -- the filter's own name
    since: Optional[str] = None,
    source: Optional[str] = None,
    state: Optional[str] = None,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """At most five vault entries, sources and facts alike, matching `query`, best first, each
    with why it matched (`agents-can-search-and-navigate-the-vault` FR-1 to FR-4): `{hits, total}`,
    and `unfiltered_total` when the filters left nothing. Archived entries and text held on
    another machine are never answered. A lesson is answered only when promoted unless `state`
    names another (`lessons-are-items-with-a-trigger-scope-and-life-cycle` D7). 400 for a query under two characters, or a filter that is
    not one. Each answered search is logged with its run and the ids it showed (FR-10); a 400 is
    not. No model is asked anything."""
    from ... import vault, vault_access
    from . import vault as vault_routes

    root, private = await vault_routes.roots(session, actor.project_id)
    filters = {"kind": kind, "type": type, "since": since, "source": source, "state": state}
    try:
        answer = await asyncio.to_thread(vault.search_entries, root, private, query, **filters)
    except vault.VaultError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    # Logged for the use funnel (FR-10) in its own transaction, after the answer exists: a log
    # that cannot be written is reported, and never fails the search.
    try:
        async with async_session_factory() as own:
            await vault_access.record_search(
                own,
                actor.project_id,
                actor.agent,
                actor.run_id,
                query,
                filters,
                [hit["id"] for hit in answer["hits"]],
            )
    except Exception:
        logger.warning("could not log a vault search in %s", actor.project_id, exc_info=True)
    return answer


@router.get("/vault/entries/{entry_id}")
async def read_vault_entry(
    entry_id: str,
    offset: int = Query(default=0, ge=0),
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """One vault entry with a page of its text, from *offset*.

    The first page of an entry that exists counts as one read by an agent
    (`the-vault-map-is-shaped-by-what-agents-ask-for`), recorded against the credential's agent
    (`the-vault-names-who-read-an-entry`) and logged with its run, for the use funnel
    (`agents-can-search-and-navigate-the-vault` FR-10); a later page, and a 404, do not.
    """
    from ... import context_pack, vault_access
    from . import vault as vault_routes

    entry = await vault_routes.read_one(session, actor.project_id, entry_id, offset)
    if offset == 0:
        # A cited fact this run was pushed counts as read by it (`builders-and-reviewers-get-the-
        # facts-their-requirements-cite`, FR-8): its own transaction, never failing the read.
        try:
            async with async_session_factory() as own:
                await context_pack.note_read(own, actor.project_id, actor.run_id, entry_id)
                await own.commit()
        except Exception:
            logger.warning("could not log a pushed fact read of %s", entry_id, exc_info=True)
        try:
            async with async_session_factory() as own:
                count = await vault_access.record_fetch(
                    own, actor.project_id, entry_id, actor.agent
                )
                await vault_access.record_read(
                    own, actor.project_id, entry_id, actor.agent, actor.run_id
                )
                readers = await vault_access.readers_for(own, actor.project_id)
            entry = vault_access.annotate(entry, count, readers.get(entry_id))
        except Exception:
            logger.warning("could not count a vault read of %s", entry_id, exc_info=True)
    return entry


class VaultReportCreate(RequestModel):
    entry_id: str = Field(max_length=64)
    # Bounded loosely here so that an over-long message answers the vault's 400 naming the limit.
    message: str = Field(max_length=100_000)


@router.post("/vault/reports", status_code=status.HTTP_201_CREATED)
async def file_vault_report(
    body: VaultReportCreate,
    background: BackgroundTasks,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """File a report that a vault entry is wrong, for the manager's vault-reports job.

    The reporter is the run's agent and run, from its credential; the body cannot name one (D1).
    404 for an entry whose record is not on this machine, 400 for an empty or over-long message,
    409 naming the report already open on the entry. The review runs after the answer is sent, and
    not at all while the job is off: the report then waits, pending.
    """
    from ... import vault, vault_reports
    from . import vault as vault_routes

    root, private = await vault_routes.roots(session, actor.project_id)
    try:
        report = await asyncio.to_thread(
            vault.add_report,
            root,
            private,
            entry_id=body.entry_id,
            message=body.message,
            reporter={"agent": actor.agent, "run_id": actor.run_id},
        )
    except vault.VaultError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    await persist_event(
        session,
        actor.project_id,
        "vault_report_filed",
        {"subject": {"report": report["id"], "entry": report["entry"]}, "run_id": actor.run_id},
        agent=actor.agent,
    )
    background.add_task(vault_reports.review_in_background, actor.project_id, report["id"])
    return report


async def _chapters_surface(session: AsyncSession, project_id: str):
    from ... import project_thread
    from .thread import vault_additions

    return await project_thread.build(
        session, project_id, await vault_additions(session, project_id)
    )


@router.get("/chapters")
async def read_chapters(
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """The project's chapters now, every version of them (newest first, each with its author, who
    asked, when and why) and the surface knots no chapter holds yet. Works whether the chapters
    job is on or off."""
    from ... import chapters

    thread = await _chapters_surface(session, actor.project_id)
    return await chapters.read(session, actor.project_id, thread)


class ChaptersSave(RequestModel):
    chapters: List[Dict[str, Any]]
    reason: str = Field(max_length=2000)


@router.post("/chapters")
async def save_chapters(
    body: ChaptersSave,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Save the complete set of chapters as a new version under the calling agent's name, through
    the validation the manager's job goes through: every citation resolves and every surface knot
    sits in exactly one chapter. Refused with 422 naming each problem; the previous version stays.
    The agent is acting on a user's ask, so the save may change existing chapters."""
    from contextlib import suppress

    from ... import chapters
    from .vault import project_root

    thread = await _chapters_surface(session, actor.project_id)
    repo: Optional[Path] = None
    with suppress(HTTPException):
        repo = await project_root(session, actor.project_id)
    try:
        result = await chapters.save(
            session,
            actor.project_id,
            chapters=body.chapters,
            surface=chapters.surface_keys(thread),
            author=actor.agent,
            reason=body.reason,
            asked_for=True,
            repo=repo,
        )
    except chapters.ChapterRefusedError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": str(exc), "problems": exc.problems},
        ) from exc
    return {"version": result.version}


async def granted_vault_roots(
    session: AsyncSession, project_id: str, agent: str, project_root: Path
) -> List[Path]:
    """Extra roots the operator granted this agent (reach-1019): its own grants, else the
    project's, with `{temp}`/`{project}` resolved as its run's judge sees them. Any access counts,
    `read` included: the Hub reads the file, the agent writes nothing."""
    from ...reach import effective_grants, grants_env_value

    project_row = await session.get(Project, project_id)
    agent_row = (
        await session.execute(
            select(Agent).where(Agent.project_id == project_id, Agent.name == agent)
        )
    ).scalar_one_or_none()
    if project_row is None:
        return []
    granted = grants_env_value(
        effective_grants(project_row.reach_grants, agent_row.reach_grants if agent_row else None),
        project_root=str(project_root),
    )
    if not granted:
        return []
    return [Path(root["path"]) for root in json.loads(granted)["roots"]]


async def _agent_vault_reach(session: AsyncSession, actor: AgentActor):
    """Where this run's paths may resolve: its workspace, the project directory and its grants."""
    from ... import vault_intake
    from . import vault as vault_routes

    run = await session.get(Run, actor.run_id)
    workspace = Path(run.workspace_dir) if run is not None and run.workspace_dir else None
    project_root = await vault_routes.project_root(session, actor.project_id)
    return vault_intake.agent_reach(
        workspace,
        project_root,
        await granted_vault_roots(session, actor.project_id, actor.agent, project_root),
    )


@router.post("/vault/paths")
async def add_vault_paths(
    body: VaultPathsAdd,
    background: BackgroundTasks,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Add files and folders to the vault by path; the Hub reads them (vault-1019).

    A relative path is looked up in the run's workspace, then the project directory; any path
    must resolve inside one of them, else that file is refused naming both. Every source added
    records `added_by` as this run's agent, from its credential: the body cannot name one. One
    result per file (added, skipped as a duplicate, refused with its reason); `distil` is
    required. See `vault.add_paths` for the refusals before anything is written.
    """
    from . import vault as vault_routes

    reach = await _agent_vault_reach(session, actor)
    answer = await vault_routes.add_paths(
        session, background, actor.project_id, body, reach=reach, added_by=actor.agent
    )
    added = answer["counts"]["added"]
    if added:
        await persist_event(
            session,
            actor.project_id,
            "vault_sources_added",
            {
                "subject": {
                    "sources": [
                        r["source"]["id"] for r in answer["results"] if r["status"] == "added"
                    ]
                },
                "counts": answer["counts"],
                "distil": body.distil,
                "run_id": actor.run_id,
            },
            agent=actor.agent,
        )
    return answer


class VaultPassageReplace(RequestModel):
    old: str = Field(max_length=1_100_000)
    new: str = Field(max_length=1_100_000)


class VaultTextAppend(RequestModel):
    text: str = Field(max_length=1_100_000)


class VaultFileReplace(RequestModel):
    path: str = Field(max_length=4096)


async def _vault_change(
    session: AsyncSession,
    actor: AgentActor,
    source_id: str,
    action: str,
    change,
    *,
    reads_files: bool = False,
    changed: bool = True,
):
    """Run one vault change as this run's agent, the actor built from the credential only (never
    from the body), and answer as the operator's route does. `change(root, private, actor)` is the
    vault call; a refusal answers its own status and changes nothing."""
    from ... import vault
    from . import vault as vault_routes

    root, private = await vault_routes.roots(session, actor.project_id)
    who = vault.agent_actor(actor.agent, actor.run_id)
    try:
        entry = await asyncio.to_thread(change, root, private, who)
    except vault.VaultError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    await persist_event(
        session,
        actor.project_id,
        "vault_source_changed",
        {"subject": {"source": source_id}, "action": action, "run_id": actor.run_id},
        agent=actor.agent,
    )
    if not changed:
        return entry
    return await vault_routes.after_change(
        actor.project_id, root, private, entry, reads_files=reads_files
    )


@router.post("/vault/sources/{entry_id}/replace-passage")
async def replace_vault_passage(
    entry_id: str,
    body: VaultPassageReplace,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Replace the one occurrence of `old` in a text source by `new`. 400 saying whether `old`
    occurs nowhere or more than once; 409 for a file source (changed by replacing it)."""
    from ... import vault

    return await _vault_change(
        session,
        actor,
        entry_id,
        "replace-passage",
        lambda root, private, who: vault.replace_passage(
            root, private, entry_id, old=body.old, new=body.new, actor=who
        ),
    )


@router.post("/vault/sources/{entry_id}/append")
async def append_vault_text(
    entry_id: str,
    body: VaultTextAppend,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Add text to the end of a text source; 409 for a file source."""
    from ... import vault

    return await _vault_change(
        session,
        actor,
        entry_id,
        "append",
        lambda root, private, who: vault.append_text(
            root, private, entry_id, text=body.text, actor=who
        ),
    )


@router.post("/vault/sources/{entry_id}/replace-file")
async def replace_vault_file(
    entry_id: str,
    body: VaultFileReplace,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Replace a PDF or image source's file with the file `path` names, reached and checked as
    `vault_add` reaches a path (same reasons); 409 for a text source."""
    from ... import vault, vault_intake

    reach = await _agent_vault_reach(session, actor)
    try:
        media_type, data = await asyncio.to_thread(vault_intake.read_replacement, body.path, reach)
    except vault_intake.IntakeError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return await _vault_change(
        session,
        actor,
        entry_id,
        "replace-file",
        lambda root, private, who: vault.replace_file(
            root, private, entry_id, media_type=media_type, data=data, actor=who
        ),
        reads_files=True,
    )


@router.post("/vault/sources/{entry_id}/archive")
async def archive_vault_source(
    entry_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Archive a source: it and its facts leave the map, the turn's vault line and the checks."""
    from ... import vault

    return await _vault_change(
        session,
        actor,
        entry_id,
        "archive",
        lambda root, private, who: vault.archive_source(root, private, entry_id, actor=who),
        changed=False,
    )


@router.post("/vault/sources/{entry_id}/restore")
async def restore_vault_source(
    entry_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Restore an archived source; 409 for one that is not archived."""
    from ... import vault

    return await _vault_change(
        session,
        actor,
        entry_id,
        "restore",
        lambda root, private, who: vault.restore_source(root, private, entry_id, actor=who),
        changed=False,
    )


@router.post("/mcp-adapter-online", status_code=status.HTTP_204_NO_CONTENT)
async def report_mcp_adapter_online(
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
) -> None:
    """The adapter reporting that this run's harness did start it.

    Not an operation, and deliberately not an MCP tool: a transport fact, posted by
    `hub/hub/mcp_server.py` before it serves its first request. It is the only *measurement* the
    Hub has that a harness honours an injected server. Everything else it could ask is either a
    declaration by the operator or, as `probe_mcp_registered` was, a separate process answering a
    different question (`launchability`'s access-path comment, `design.md` D10).

    `described_access_path` reads it as a fact about the *next* run of this agent — the turn-start
    notice for this one was composed before the process existed. A run whose harness silently
    ignores `--mcp-config` never reaches here, and so is never told it has tools.

    Idempotent, and the first report wins: the instant the harness started the server is the fact,
    and a restart within one run does not make it later. `204` because nothing about the caller's
    behaviour depends on the answer — an adapter that cannot report in must still serve.
    """
    run = await session.get(Run, actor.run_id)
    if run is None:
        return
    # `a-run-reaches-the-hub-without-mcp` D1: the stamp and `harness_mcp_status = connected` (by
    # its precedence: never over a harness's `failed`) in one commit, and a Copilot wait woken only
    # after it. Should recording or the commit raise, the route answers 500 having written
    # nothing; the adapter swallows that, a waiter times out, and the run is told the call command
    # -- a false negative in the safe direction.
    if run.mcp_adapter_online_at is None:
        run.mcp_adapter_online_at = datetime.now(timezone.utc)
    await record_harness_mcp_status(session, actor.run_id, "connected", source="announce")
    await session.commit()
    mcp_announce.notify(actor.run_id)


@router.get("/recall/{output_id}")
async def recall(
    output_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Materialise one observation a checkpoint cited, exactly as it was recorded.

    Identity comes from the run's minted credential via `get_agent_actor` — never from the
    request, which is the rule the whole agent-actions namespace exists to keep. A caller cannot
    ask to be someone else, so the grant cannot be talked around.
    """
    try:
        return await recall_observation(session, actor.agent, actor.project_id, output_id)
    except AccessDeniedError as exc:
        # 404, not 403. Confirming that an id exists but is out of reach is itself a disclosure,
        # and "no such observation" and "not cited by a checkpoint you may read" must be
        # indistinguishable from the outside.
        raise HTTPException(status_code=404, detail=str(exc)) from exc


async def _record_the_wait_and_park(
    session: AsyncSession,
    actor: AgentActor,
    questions: Sequence[Question],
) -> None:
    """Record the deadline of the wait these questions start, and park the run's bound task.

    One write for both, because they are one fact: this run has stopped, it is waiting on a person,
    and this is how long it will wait.

    F14: until this, a task only reached `blocked` when the asking run *ended*, so for the whole
    length of every `ask_user` the board read `in_progress` with no reason — it claimed the work was
    progressing while nothing was happening and the answer was on the operator's desk.

    **Here rather than in `ask_question_for_actor`.** That helper is shared with the operator-facing
    `POST /questions`, which has no run and no binding, and a park there would be a park with no
    asker. It is the obvious wrong place, which is why this says so.

    **Blocking only.** `ask_user(blocking=False)` is the agent leaving a note and carrying on, and a
    task parked on a note would make the status mean "an agent mentioned something" — the rule
    `unanswered_blocking_question` already states of itself.

    **Its own commit.** `ask_question_for_actor` commits and refreshes before it returns
    (`questions.py`), so the park is a second write with no transaction of its own to join; in the
    batch route it would otherwise be flushed by accident by the next question's create.

    **And it never costs the agent its question.** The question is committed by the time this runs
    and the run is about to start waiting on it, so a park that raises must not turn a successful ask
    into a failed one. Caught and logged. `run_divergence.evaluate_run_end` still parks at the run
    boundary, and after this change that fallback's real remaining job is exactly this case.
    """
    blocking = [question for question in questions if question.blocking]
    if not blocking or not actor.run_id:
        return

    try:
        run = await session.get(Run, actor.run_id)
        if run is None:
            return

        # The deadline, stamped Hub-side from the Hub's own inputs and never told to the Hub by
        # anybody (design D3). Before the commit and before the response, so the tool's own
        # `time.monotonic() + QUESTION_ANSWER_TIMEOUT` — computed after this request returns, with
        # a poll interval before its first check — is always *later* than this. The refusal in
        # `POST /questions/wait-ended` can therefore reject a forged early report and can never
        # reject a genuine one, and no cross-process clock comparison is involved: the Hub compares
        # its own `now` against its own stamp.
        agent_row = (
            await session.execute(
                select(Agent).where(Agent.project_id == actor.project_id, Agent.name == actor.agent)
            )
        ).scalar_one_or_none()
        expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=effective_question_wait(agent_row)
        )
        for question in blocking:
            question.wait_expires_at = expires_at
            # The run is waiting on the operator now, which is not its turn going quiet
            # (`a-long-command-does-not-kill-a-codex-or-copilot-turn` FR-6).
            run_waits.begin(actor.run_id, question.id, expires_at.timestamp())

        # Everything below is the park, and it only applies to a run that holds a task. A wait on a
        # question asked by an unbound run is still recorded above: `ask_user` will report its
        # expiry either way, and a question with no deadline could never be reported at all.
        if not run.task_id:
            await session.commit()
            return
        task = await session.get(Task, run.task_id)
        if task is None:
            await session.commit()
            return
        # Every question of the batch, in batch order. The first one that can park does; the rest
        # take `block_task_for_question`'s already-blocked branch, which records `blocked_task_id`
        # and changes nothing else. That is what makes a batch one wait rather than four, without a
        # line of batch-specific logic here (design D2).
        parked_on: Optional[Question] = None
        for question in blocking:
            if await block_task_for_question(session, run, task, question) is not None:
                parked_on = parked_on or question
        await session.commit()
    except Exception:
        logger.warning(
            "Could not park task for a blocking question asked by run %s",
            actor.run_id,
            exc_info=True,
        )
        return

    # Only when the transition actually happened, matching `evaluate_run_end`'s condition, so a
    # batch of four announces once — and named with the question that parked it rather than the
    # first of the batch, so the event and `blocked_reason` describe the same question.
    if parked_on is not None:
        await announce_block(session, run, task, parked_on)


async def _asks_only_notes(session: AsyncSession, actor: AgentActor) -> bool:
    """Is *actor* the Hub's own mender, whose every question is a note?

    The mender is woken by a stall, usually while the operator is away, and a four-minute wait on a
    sleeping person only ends in "nobody responded": on 2026-10-26/27 :8000's mender asked 27
    blocking questions and all 27 waits ran out. So whatever `blocking` it passes, the Hub records
    its question as a note -- nobody waits on it, no deadline is stamped, no task is parked
    (`_record_the_wait_and_park` skips a non-blocking question) -- and its answer is delivered as a
    later message. Decided here, in the Hub, so a model that passes `blocking: true` cannot override
    it. No operator-presence signal exists to decide it any more finely
    (`the-mender-wakes-only-for-real-stalls`, D3).
    """
    from ... import stalls

    agent = (
        await session.execute(
            select(Agent).where(Agent.project_id == actor.project_id, Agent.name == actor.agent)
        )
    ).scalar_one_or_none()
    return stalls.is_mender(agent)


@router.post("/questions", response_model=QuestionResponse, status_code=status.HTTP_201_CREATED)
async def ask_operator_question(
    body: AgentQuestionCreate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    question = QuestionCreate(
        from_agent=actor.agent,
        question=body.question,
        blocking=body.blocking and not await _asks_only_notes(session, actor),
        options=list(body.options or []),
        header=body.header,
        multi_select=body.multi_select,
    )
    created = await ask_question_for_actor(
        question,
        project_id=actor.project_id,
        from_agent=actor.agent,
        created_by_run_id=actor.run_id,
        session=session,
    )
    await _record_the_wait_and_park(session, actor, [created])
    return created


@router.post(
    "/questions/batch",
    response_model=AgentQuestionBatchResponse,
    status_code=status.HTTP_201_CREATED,
)
async def ask_operator_question_batch(
    body: AgentQuestionBatchCreate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Ask several questions at once, as rows sharing one batch identity.

    Validation happens before anything is written — Pydantic rejects the whole body if any entry
    is missing its structure — so a batch is never half-created, and the agent retries with a
    complete set rather than leaving the operator a partial prompt.
    """
    batch_id = f"qbatch-{short_id()}"
    total = len(body.questions)
    created = []
    blocking = body.blocking and not await _asks_only_notes(session, actor)
    for index, entry in enumerate(body.questions):
        question = QuestionCreate(
            from_agent=actor.agent,
            question=entry.question,
            blocking=blocking,
            options=list(entry.options or []),
            header=entry.header,
            multi_select=entry.multi_select,
        )
        created.append(
            await ask_question_for_actor(
                question,
                project_id=actor.project_id,
                from_agent=actor.agent,
                created_by_run_id=actor.run_id,
                session=session,
                batch_id=batch_id,
                batch_index=index,
                batch_size=total,
            )
        )
    await _record_the_wait_and_park(session, actor, created)
    return AgentQuestionBatchResponse(
        batch_id=batch_id,
        questions=[QuestionResponse.model_validate(row) for row in created],
    )


class WaitEndedReport(RequestModel):
    """The ids of the questions this run has stopped waiting on.

    No deadline, no duration and no timestamp: everything the refusal below compares against is
    already the Hub's own (design D3). The caller states only *which* waits ended, never *when* or
    *for how long*.
    """

    question_ids: List[str] = Field(min_length=1, max_length=8)


@router.post("/questions/wait-ended")
async def report_wait_ended(
    body: WaitEndedReport,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Report that this run has stopped waiting for an answer.

    Not a decision and not a release request — a report of a fact the Hub can check. The shipped
    analogue is `expire_permission_request` below: the same fact, reported by the same kind of tool
    over the same channel, and its docstring states the design in one line — *"The run reports and
    the run's end sweeps"*. This change takes both halves; `run_divergence.evaluate_run_end` is the
    other one.

    **Deliberately not an `@mcp.tool()`** (design D4). It is not a capability, so it is not in the
    agent's surface and no model can be prompted into calling it; `ask_user` calls it directly over
    the credential it already holds.

    Refused per question, silently skipped rather than erroring the batch, because a batch where
    one question was answered and three expired is the ordinary case:

    * not asked by the calling run — you may only report your own wait;
    * no `wait_expires_at` — a question nobody waited on cannot have stopped being waited on;
    * unanswered, with a `wait_expires_at` that has not passed — the report must describe a fact,
      not create one. This is the refusal that keeps this a report rather than a lever, and it is
      only worth anything because the deadline it compares against is the Hub's own.

    **Already answered is not a refusal** (`a-late-answer-is-delivered`, design D3). The tool names
    exactly the questions it did not see resolved, so a named question the Hub has answered was
    answered after the tool's last poll for it, and the run never received it. Its wait's end is
    recorded — the task then says it went ahead without that answer, which is what happened — and
    the answer is delivered as queued input once its batch is complete. There is no deadline check
    on that branch: nothing is released, and the genuine tool never reports a question it received.

    **Already declined, or already recorded** (by an earlier call or by the run-end sweep), is
    accepted and changes nothing: the fact the caller asserts is true, and arriving second is the
    normal case for a report-plus-sweep pair. A decline is a decision handed back, not silence, so
    a question already declined when the record would be written is not recorded as a wait that
    ended. (A decline arriving after the record leaves it: the run did go ahead without an answer.)

    Every write goes through `record_wait_ended`'s guarded `UPDATE`, and **what it wrote decides
    delivery, not what was loaded** (design D4): an answer or a decline can commit between this
    route loading a question and writing it. So the batch keys come from the rows this request
    stamped, re-read after commit, and whichever of the answer and this report commits second sees
    the other's write.

    Returns which ids were accepted, so the tool's own behaviour is testable from the outside.
    """
    now = datetime.now(timezone.utc)
    accepted: List[str] = []
    stamped: List[str] = []
    run = await session.get(Run, actor.run_id) if actor.run_id else None
    # Read once, before the loop: a rollback below expires `run`, and a lazy load of its id on the
    # next iteration would happen inside the async session (Round 4, F-H).
    run_id = run.id if run is not None else None

    for question_id in body.question_ids:
        question = await session.get(Question, question_id)
        if question is None or question.project_id != actor.project_id:
            continue
        if run_id is None or question.created_by_run_id != run_id:
            continue
        if question.wait_expires_at is None:
            continue
        # The one decision taken on the row as loaded. Stale only in the safe direction: a row
        # answered since the load is refused here rather than let through the answered branch.
        if not question.answered and not wait_has_expired(question, now):
            continue
        run_waits.end(run_id, question_id)

        try:
            if await record_wait_ended(session, question_id, now):
                stamped.append(question_id)
                if not question.answered:
                    await release_block_for_expired_wait(session, question, run)
            # Committed per question rather than once at the end, so a failure on the fourth
            # cannot lose the three before it. Eight is the batch cap, so this is eight commits at
            # the very worst and the ordinary case is one.
            await session.commit()
        except Exception:
            # A refusal from one question's release must not lose the `wait_ended_at` writes for
            # the others, and must not 500. The tool swallows a failed report and the agent
            # proceeds either way, so a 500 here would be indistinguishable to the caller from the
            # report never having been sent — which is the case the run-end sweep exists to catch,
            # and it must not be asked to catch this one as well.
            logger.warning(
                "Could not release the task waiting on question %s", question_id, exc_info=True
            )
            await session.rollback()
            # The rollback expired `run`, and the next question's release reads its id and agent:
            # left expired, that read is a lazy load inside the async session, which raises, and
            # one failed release would take every later one with it (Round 4, F-H).
            run = await session.get(Run, run_id)
            if question_id in stamped:
                stamped.remove(question_id)
            continue
        accepted.append(question_id)

    await _deliver_what_the_report_found_answered(session, actor.project_id, stamped)
    return {"accepted": accepted}


async def _deliver_what_the_report_found_answered(
    session: AsyncSession, project_id: str, stamped: List[str]
) -> None:
    """Deliver, once per batch, the answers the expiry report just recorded as never received.

    Keyed from the rows this request **stamped**, re-read after its commits with
    `populate_existing` — never from the rows as loaded (`a-late-answer-is-delivered`, design D4).
    An answer committed between the report's load and its write is answered by now; read stale, it
    would enter no key, and the answer route, having read the wait as live, delivered nothing
    either. A row the guarded write refused (already recorded, or declined) is not re-keyed, which
    is what keeps a second report of the same ids from delivering twice.

    One delivery per batch, not per question: two late answers from one batch reported together
    would otherwise queue the batch twice.
    """
    if not stamped:
        return
    result = await session.execute(
        select(Question).where(Question.id.in_(stamped)).execution_options(populate_existing=True)
    )
    rows = {row.id: row for row in result.scalars().all()}
    keyed: Dict[str, Question] = {}
    for question_id in stamped:
        row = rows.get(question_id)
        if row is not None and row.answered:
            keyed.setdefault(row.batch_id or row.id, row)

    for question in keyed.values():
        delivered = await deliver_batch_if_complete(session, question, project_id)
        if delivered is not None:
            await announce_queued_answer(session, project_id, question, *delivered)


@router.get("/questions/{question_id}", response_model=QuestionResponse)
async def get_own_question(
    question_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    question = await session.get(Question, question_id)
    if (
        question is None
        or question.project_id != actor.project_id
        or question.from_agent != actor.agent
    ):
        raise HTTPException(status_code=404, detail="Question not found")
    # The asker reading its answer in-run is the delivery; a queued copy would start a paid turn
    # that only repeats it (F651).
    for entry in await withdraw_delivery_read_in_run(session, question):
        payload = {"entry_id": entry.id, "agent": entry.agent, "question_id": question.id}
        await persist_event(
            session, actor.project_id, "queue_entry_withdrawn", payload, agent=entry.agent
        )
        await sse_manager.broadcast(actor.project_id, "queue_entry_withdrawn", payload)
    return question


@router.post("/agents/request", status_code=status.HTTP_201_CREATED)
async def request_governed_agent(
    body: BoundAgentRequest,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    return await request_agent(
        AgentRequest(**body.model_dump(), run_id=actor.run_id),
        project=(actor.project_id, actor.project_id),
        session=session,
    )


@router.post("/jobs", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
async def create_governed_job(
    body: AgentJobCreate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    return await create_job(
        JobCreate(**body.model_dump(), source="hub"),
        project=(actor.project_id, actor.project_id),
        session=session,
        agent_identity=actor.agent,
        run_identity=actor.run_id,
    )


@router.patch("/jobs/{job_id}", response_model=JobResponse)
async def update_governed_job(
    job_id: str,
    body: JobUpdate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    return await update_job(
        job_id,
        body,
        project=(actor.project_id, actor.project_id),
        session=session,
        agent_identity=actor.agent,
        run_identity=actor.run_id,
    )


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_governed_job(
    job_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    return await delete_job(
        job_id,
        project=(actor.project_id, actor.project_id),
        session=session,
        agent_identity=actor.agent,
        run_identity=actor.run_id,
    )


@router.post("/jobs/{job_id}/archive", response_model=JobResponse)
async def archive_governed_job(
    job_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Archive scheduled work — and this is the one job route that needs a person first.

    Unchanged in shape from its four neighbours, deliberately: the always-ask rule is imposed by
    `jobs.archive_job` itself (`hub/hub/operator_direction.py`, §3.1 of
    `2026-09-07-an-agent-without-mcp-is-not-told-it-has-nothing`), so it reaches this caller and the
    operator's own by the same code, and this adapter cannot be the place it is remembered or
    forgotten. A caller here is refused with `409` and a `permission_request_id` until the operator
    answers; see that module for the protocol and for why it is a poll rather than a held request.
    """
    return await archive_job(
        job_id,
        project=(actor.project_id, actor.project_id),
        session=session,
        agent_identity=actor.agent,
        run_identity=actor.run_id,
    )


@router.post("/jobs/{job_id}/run")
async def run_governed_job(
    job_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    return await run_job(
        job_id,
        project=(actor.project_id, actor.project_id),
        session=session,
        agent_identity=actor.agent,
        run_identity=actor.run_id,
    )


class PermissionDecisionCreate(RequestModel):
    """One permission decision a run has *already* made and is reporting.

    Past tense throughout: the run answered Claude before calling this, so nothing here can
    change the outcome. See `mcp_server._report_decision`.
    """

    tool_name: str = Field(max_length=128)
    tool_use_id: str = Field(default="", max_length=128)
    allowed: bool
    reason: str = Field(default="", max_length=1000)


async def _operator_already_refused(
    session: AsyncSession, actor: AgentActor, tool_use_id: str
) -> bool:
    """Did the operator refuse this exact tool call through a card of their own?

    Answered from the request row rather than from which branch of `approve_tool_call` produced
    the decision, so a retried report, or any other client, cannot write the second row either.
    An empty `tool_use_id` cannot be joined on and is treated as "no" — the locally decided path,
    which is the one that omits it, has no card behind it in the first place.
    """
    from ...db.models import PermissionRequest

    if not tool_use_id:
        return False
    found = (
        await session.execute(
            select(PermissionRequest.id).where(
                PermissionRequest.project_id == actor.project_id,
                PermissionRequest.run_id == actor.run_id,
                PermissionRequest.tool_use_id == tool_use_id,
                PermissionRequest.status == "denied",
            )
        )
    ).first()
    return found is not None


@router.post("/permission-decisions", status_code=status.HTTP_202_ACCEPTED)
async def record_permission_decision(
    body: PermissionDecisionCreate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Record a run's permission decision so a refusal is visible to the operator.

    Only refusals are persisted. An allowed call is the unremarkable case and would bury the
    interesting one under a row per tool call; a refusal is the thing the operator can act on,
    and is the gap `2026-08-06-operator-in-the-loop-turns` records — an agent that hits a wall
    while the one person who could widen it never learns it happened.

    A refusal the *operator* made is skipped, because `decide_permission_request` already wrote
    it. The run reports every decision it reached, including the ones handed to it from a card,
    so an operator who pressed Deny once was shown two identical warnings a second apart and had
    no way to tell that from an agent that tried the same call twice. The card is the join:
    a request for this run and tool call already sitting at `denied` means the timeline has it.

    Returns 202 rather than 201: the caller is not waiting on this and discards the response.
    """
    # Every decision is traced, allowed ones too: this report is the only place the Hub sees an
    # allowed call's decision (trace-1019). Before the de-duplication below, which is about the
    # Activity line, not about what was decided.
    await _trace_decision(session, actor, body)
    if not body.allowed and await _operator_already_refused(session, actor, body.tool_use_id):
        await session.commit()
        return {"recorded": False}
    if not body.allowed:
        await persist_event(
            session,
            project_id=actor.project_id,
            event_type="permission_denied",
            agent=actor.agent,
            data={
                # In the data too (F656): the Activity line names who was refused from here.
                "agent": actor.agent,
                "tool_name": body.tool_name,
                "tool_use_id": body.tool_use_id,
                "reason": body.reason,
                "run_id": actor.run_id,
            },
            severity="warn",
        )
        await sse_manager.broadcast(
            actor.project_id,
            "permission_denied",
            {"agent": actor.agent, "tool_name": body.tool_name, "reason": body.reason},
        )
    await session.commit()
    return {"recorded": not body.allowed}


async def _trace_decision(
    session: AsyncSession, actor: AgentActor, body: PermissionDecisionCreate
) -> None:
    """Stage the decision's `aw.judge` span. Its source is the operator when a card for this call
    exists (the operator answered it), else the Hub's own judge in the tool server."""
    from ... import traces
    from ...db.models import PermissionRequest

    try:
        carded = (
            bool(body.tool_use_id)
            and (
                await session.execute(
                    select(PermissionRequest.id).where(
                        PermissionRequest.project_id == actor.project_id,
                        PermissionRequest.run_id == actor.run_id,
                        PermissionRequest.tool_use_id == body.tool_use_id,
                    )
                )
            ).first()
            is not None
        )
        await traces.record_judge(
            session,
            project_id=actor.project_id,
            run_id=actor.run_id,
            tool_name=body.tool_name,
            tool_use_id=body.tool_use_id,
            allowed=body.allowed,
            reason=body.reason,
            source="operator" if carded else "judge",
        )
    except Exception:  # noqa: BLE001 -- the report is observational; its trace is too
        logger.warning("tracing a permission decision failed", exc_info=True)


class WorkspaceVerdict(RequestModel):
    """What "Workspace only" would decide for the call, as the approver worked it out. Advice for
    the operator's card; it answers nothing (`an-ask-me-card-says-what-workspace-only-would-decide`,
    D3). The reason fits the record a refusal is kept in."""

    allow: bool
    reason: str = Field(max_length=1000)


class PermissionRequestCreate(RequestModel):
    """A run asking the operator to decide one tool call."""

    tool_name: str = Field(max_length=128)
    tool_use_id: str = Field(default="", max_length=128)
    tool_input: dict = Field(default_factory=dict)
    workspace_verdict: Optional[WorkspaceVerdict] = None


@router.post("/permission-requests", status_code=status.HTTP_201_CREATED)
async def open_permission_request(
    body: PermissionRequestCreate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Open a pending permission request and tell the operator it is waiting.

    The caller blocks on the answer, so this must not do anything slow or fallible beyond
    persisting the row and broadcasting.
    """
    from ...db.models import PermissionRequest

    request_id = f"perm-{short_id()}"
    session.add(
        PermissionRequest(
            id=request_id,
            project_id=actor.project_id,
            agent=actor.agent,
            run_id=actor.run_id,
            conversation_id=await conversation_id_for_run(session, actor.run_id),
            tool_name=body.tool_name,
            tool_use_id=body.tool_use_id,
            tool_input=body.tool_input,
            workspace_verdict=(
                body.workspace_verdict.model_dump() if body.workspace_verdict is not None else None
            ),
            status="pending",
        )
    )
    await session.commit()
    await sse_manager.broadcast(
        actor.project_id,
        "permission_requested",
        {
            "id": request_id,
            "agent": actor.agent,
            "tool_name": body.tool_name,
            "run_id": actor.run_id,
        },
    )
    return {"id": request_id, "status": "pending"}


@router.get("/permission-requests/{request_id}")
async def poll_permission_request(
    request_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Report a request's current status to the run waiting on it.

    Scoped to the asking agent: one run must not be able to read, or wait on, another's
    pending decision.
    """
    from ...db.models import PermissionRequest

    row = (
        await session.execute(
            select(PermissionRequest).where(
                PermissionRequest.id == request_id,
                PermissionRequest.project_id == actor.project_id,
                PermissionRequest.agent == actor.agent,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such permission request")
    return {"id": row.id, "status": row.status}


@router.post("/permission-requests/{request_id}/expire")
async def expire_permission_request(
    request_id: str,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Report that this run has stopped waiting on a decision.

    Not a decision — `record_permission_decision` reports those. This says only that nobody is
    listening any more, so the operator must not keep being offered a card whose answer can no
    longer reach anyone.

    `decided_at` is deliberately left NULL. The model states that it is what distinguishes an
    answer from a timeout, and it can only do that if a timeout does not set it: after this,
    `decided_at is not None` means exactly "a human answered this".

    Idempotent on an already-terminal row, and silent about it. The run reports and the run's end
    sweeps (design D1), so arriving second is the normal case, not an error.
    """
    from ...db.models import PermissionRequest

    row = (
        await session.execute(
            select(PermissionRequest).where(
                PermissionRequest.id == request_id,
                PermissionRequest.project_id == actor.project_id,
                PermissionRequest.run_id == actor.run_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such permission request")

    if row.status == "pending":
        row.status = "expired"
        await session.commit()
        await sse_manager.broadcast(
            actor.project_id,
            "permission_decided",
            {"id": row.id, "agent": row.agent, "status": row.status},
        )
    return {"id": row.id, "status": row.status}


class EvidenceRecord(RequestModel):
    """Evidence an agent produced, for the requirement it demonstrates.

    There is no actor field, and there will not be one: identity comes from the
    run credential this request carried. The same rule `submit_spec_document`
    follows, for the same reason.
    """

    identifier: str = Field(max_length=32)
    kind: str = Field(default="test_result", max_length=32)
    locator: str = Field(default="", max_length=4096)
    summary: str = Field(default="", max_length=10000)
    document: Optional[str] = Field(default=None, max_length=255)
    task_id: Optional[str] = Field(default=None, max_length=64)
    # What it takes to judge the piece (vis-D5): the command run, its output (kept as its last 4000
    # characters) and whether it covers the requirement `full`y or only `partial`ly.
    command: Optional[str] = Field(default=None, max_length=2000)
    output: Optional[str] = Field(default=None, max_length=200000)
    covers: Optional[str] = Field(default=None, max_length=16)
    # The tests the piece names, each marked `fails_first` (the default) or `guard` (`evidence-is-
    # shown-to-fail-without-the-change-and-test-edits-are-visible`, FR-1). At most 50, judged by
    # `requirement_evidence.check_tests`; the list's own cap only bounds the body.
    tests: Optional[List[NamedTest]] = Field(default=None, max_length=500)


class EvidenceDecision(RequestModel):
    decision: str = Field(max_length=16)
    reason: str = Field(default="", max_length=10000)
    # A reviewer's own reproduction on an acceptance, and its corrections (`evidence-review-sends-
    # work-back-only-for-what-is-wrong-with-it`, FR-1, FR-3). Open only to the run reviewing the
    # evidence's task; the author's record is kept beside it.
    command: Optional[str] = Field(default=None, max_length=10000)
    output: Optional[str] = Field(default=None, max_length=200000)
    commit: Optional[str] = Field(default=None, max_length=64)
    summary: Optional[str] = Field(default=None, max_length=10000)
    covers: Optional[str] = Field(default=None, max_length=16)


async def _find_document(session, project_id: str, ref: str):
    """A document by path, or by its `spdoc-…` id as `read_spec_document` takes it."""
    from ... import spec_lifecycle
    from ...db.models import SpecDocument

    if _DOCUMENT_ID_RE.fullmatch(ref):
        return (
            await session.execute(
                select(SpecDocument).where(
                    SpecDocument.id == ref, SpecDocument.project_id == project_id
                )
            )
        ).scalar_one_or_none()
    return await spec_lifecycle.get_document(session, project_id, ref)


async def _resolve_requirement(
    session, project_id: str, identifier: str, document: str, task_id: Optional[str] = None
):
    from ... import spec_index

    document_row = None
    if document:
        document_row = await _find_document(session, project_id, document)
        if document_row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"no specification document at {document}.",
            )
    row, why = await spec_index.resolve(
        session, project_id, identifier, document_id=document_row.id if document_row else None
    )
    if why == "ambiguous" and not document and task_id:
        # F513: identifiers are minted per document, so a bare `FR-1` is ambiguous in any project
        # with two documents. A task materialised from one document has already named it. Only
        # consulted when ambiguous, so an identifier that resolves today still resolves the same.
        task = await session.get(Task, await readable_ids.resolve(session, project_id, task_id))
        if task is not None and task.project_id == project_id and task.spec_document_id:
            row, why = await spec_index.resolve(
                session, project_id, identifier, document_id=task.spec_document_id
            )
    if why == "ambiguous":
        raise HTTPException(
            status_code=422,
            detail=(
                f"{identifier} is declared by more than one document in this project. "
                "Name the document it belongs to."
            ),
        )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"this project has no requirement {identifier}.",
        )
    return row


@router.post("/spec/evidence", status_code=status.HTTP_201_CREATED)
async def record_evidence(
    body: EvidenceRecord,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Record evidence for a requirement. It enters `awaiting`, never `accepted`.

    A run reporting that it verified something produces a record awaiting review.
    A careful agent and a careless one report success in the same words with the
    same authority, and the record has to be able to tell them apart.
    """
    from ... import project_workspace, requirement_evidence, spec_lifecycle

    # F1142: an agent usually leaves `task_id` out, so an ambiguous identifier falls back to the
    # task the calling run is working. Only for resolving; the evidence records what was named.
    resolve_through = body.task_id
    if not resolve_through and not body.document and actor.run_id:
        run_row = await session.get(Run, actor.run_id)
        if run_row is not None and run_row.project_id == actor.project_id:
            resolve_through = run_row.task_id
    requirement = await _resolve_requirement(
        session, actor.project_id, body.identifier, body.document or "", resolve_through
    )
    # The configured main line, as the operator route passes it (review LOW: this route must too).
    project_row = await session.get(Project, actor.project_id)
    try:
        workspace = await project_workspace.resolve_project_workspace(session, actor.project_id)
    except project_workspace.ProjectWorkspaceError:
        workspace = None

    try:
        evidence = await requirement_evidence.record(
            session,
            requirement,
            kind=body.kind,
            locator=body.locator,
            summary=body.summary,
            task_id=body.task_id,
            workspace=workspace,
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
            main_branch=(project_row.main_branch if project_row else None),
            command=body.command,
            output=body.output,
            covers=body.covers,
            tests=body.tests,
        )
    except requirement_evidence.EvidenceRefusedError as exc:
        raise HTTPException(
            status_code=exc.http_status or status.HTTP_409_CONFLICT,
            detail={"message": str(exc), "code": exc.code},
        ) from exc

    # FR-9, D3: a pushed lesson named in the summary counts as named.
    from ... import context_pack

    await context_pack.note_named(
        session, actor.project_id, actor.run_id, context_pack.EVIDENCE, body.summary
    )
    await session.commit()
    if actor.run_id:
        run_liveness.runs_that_recorded_evidence.add(actor.run_id)
    await sse_manager.broadcast(
        actor.project_id,
        "spec_updated",
        {"evidence": evidence.id, "requirement": requirement.identifier},
    )
    # **With its footprint**, for the reason the operator's handler carries one (finding F71): this
    # is the moment the recorder is looking, and it is the last moment they can still say the
    # evidence describes the wrong tree. It matters more here than there — a footprint's
    # `outside_workspace_writes` is only ever non-empty for a *run*, so an agent is the only
    # recorder who can be told that the tree its evidence names is missing part of its own work,
    # and until now the only response carrying that fact was one no agent receives.
    from .spec import _footprints_for, footprint_view

    prints = await _footprints_for(session, [evidence.id])
    body_out = {
        "id": evidence.id,
        "identifier": requirement.identifier,
        "review_state": evidence.review_state,
        "digest": evidence.digest,
        "recording_run_live": bool(evidence.run_id and run_liveness.run_is_live(evidence.run_id)),
        # Taken mid-turn, so provisional until the run-end re-stamp (D7).
        "footprint": footprint_view(prints.get(evidence.id), provisional=True),
    }
    if getattr(evidence, "revised", False):
        # A re-record in the same live run revised its own undecided row: 200, not 201.
        return JSONResponse(status_code=status.HTTP_200_OK, content={**body_out, "revised": True})
    return body_out


@router.get("/model-record")
async def read_model_record(
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """This project's work per model, for an author judging which model suits a task."""
    from ...model_record import model_record

    return await model_record(session, actor.project_id)


class SettingsProposalEntryIn(RequestModel):
    """One setting a proposal names. Typed loosely on purpose: `settings_proposals.create` judges
    each entry and refuses naming it, which a request-validation 422 could not do."""

    setting: Any = None
    value: Any = None
    purpose: Any = None


class SettingsProposalCreate(RequestModel):
    summary: str = Field(default="", max_length=2000)
    entries: List[SettingsProposalEntryIn] = Field(default_factory=list)


@router.post("/settings-proposals", status_code=status.HTTP_201_CREATED)
async def propose_settings_change(
    body: SettingsProposalCreate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Ask the operator to change settings, as a proposal (`agents-propose-settings-changes-the-
    operator-edits-and-applies`, FR-1, D4). Changes nothing: only the operator's Apply does (FR-3). The
    proposal is recorded with this run's agent, run and conversation, never with the body's."""
    from ... import settings_proposals

    try:
        proposal = await settings_proposals.create(
            session,
            actor.project_id,
            source="agent",
            entries=[entry.model_dump() for entry in body.entries],
            summary=body.summary,
            from_agent=actor.agent,
            run_id=actor.run_id,
            conversation_id=await conversation_id_for_run(session, actor.run_id),
        )
    except settings_proposals.ProposalRefusedError as exc:
        await session.rollback()
        raise HTTPException(status_code=422, detail=exc.detail()) from exc
    presented = await settings_proposals.present(session, proposal)
    return {
        "id": proposal.id,
        "status": proposal.status,
        "entries": [
            {"setting": entry["setting"], "label": entry["label"], "group": entry["group"]}
            for entry in presented["entries"]
        ],
    }


@router.get("/settings")
async def read_settings(
    prefix: str = Query("", max_length=512),
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The current value of every setting a proposal may name whose address starts with
    *prefix* (FR-13). Credentials are never read, and every value is redacted (D7)."""
    from ... import settings_registry

    reader = settings_registry.Reader(session, actor.project_id)
    return {"settings": await reader.read_settings(prefix)}


@router.get("/spec/evidence")
async def list_evidence_for_agent(
    identifier: Optional[str] = Query(None),
    document: Optional[str] = Query(None),
    review_state: Optional[str] = Query(None),
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """The evidence this project holds, so an agent asked to judge it can find it.

    Deciding names a specific piece of evidence. Without a way to discover what exists, an agent
    granted acceptance has nothing to act on and the grant is decorative — which is why this ships
    with the tools rather than after them.

    **Who produced each row is part of the answer.** An agent may not decide evidence it produced
    itself, so one that cannot see the producer learns that rule by being refused once per row.
    """
    from ...db.models import RequirementEvidence, SpecRequirement
    from .spec import _evidence_views

    if identifier:
        requirement = await _resolve_requirement(
            session, actor.project_id, identifier, document or ""
        )
        query = select(RequirementEvidence).where(
            RequirementEvidence.requirement_id == requirement.id
        )
    elif document:
        # F416: `document` alone used to be silently dropped here, so a call scoped to one
        # document read the whole project's evidence and still answered 200 — it "succeeded" by
        # not doing what it was asked. Resolved the same way `_resolve_requirement` resolves a
        # document (by path, project-scoped) and scoped to that document's own requirements.
        document_row = await _find_document(session, actor.project_id, document)
        if document_row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"no specification document at {document}.",
            )
        query = (
            select(RequirementEvidence)
            .join(SpecRequirement, RequirementEvidence.requirement_id == SpecRequirement.id)
            .where(
                RequirementEvidence.project_id == actor.project_id,
                SpecRequirement.document_id == document_row.id,
            )
        )
    else:
        query = select(RequirementEvidence).where(
            RequirementEvidence.project_id == actor.project_id
        )
    if review_state:
        query = query.where(RequirementEvidence.review_state == review_state)

    rows = list(
        (await session.execute(query.order_by(RequirementEvidence.produced_at))).scalars().all()
    )

    # The `FR-n` the agent actually reasons in. `_evidence_view` carries `requirement_id`, which is
    # a database id and names nothing an agent has ever seen.
    identifiers = dict(
        (
            await session.execute(
                select(SpecRequirement.id, SpecRequirement.identifier).where(
                    SpecRequirement.id.in_([row.requirement_id for row in rows] or [""])
                )
            )
        ).all()
    )
    views = await _evidence_views(session, actor.project_id, rows)
    return {
        "evidence": [
            {**view, "identifier": identifiers.get(row.requirement_id)}
            for row, view in zip(rows, views, strict=True)
        ]
    }


@router.post("/spec/evidence/{evidence_id}/decision")
async def decide_evidence(
    evidence_id: str,
    body: EvidenceDecision,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Accept or reject evidence, if the operator granted this agent that capability.

    Refused twice over for an agent deciding about its own work: the check is on
    agent identity rather than run identity, because every turn is a new run and
    a run-based check is satisfied by an agent simply continuing.
    """
    from ... import requirement_evidence, spec_lifecycle
    from ...db.models import RequirementEvidence, SpecRequirement

    evidence = await session.get(RequirementEvidence, evidence_id)
    if evidence is None or evidence.project_id != actor.project_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Evidence not found")

    from ... import run_divergence

    # F621, as on the operator's route: a review this decision may release, asked before it.
    held_review = await run_divergence.held_review_before_a_decision(session, evidence)
    try:
        review = await requirement_evidence.decide(
            session,
            evidence,
            decision=body.decision,
            reason=body.reason,
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
            reproduction=requirement_evidence.Reproduction(
                command=body.command,
                output=body.output,
                commit=body.commit,
                summary=body.summary,
                covers=body.covers,
            ),
        )
    except requirement_evidence.EvidenceRefusedError as exc:
        # 403 for the two capability refusals; the refusal itself overrides that where it is a
        # validation error rather than an authorisation one (F8).
        raise HTTPException(
            status_code=exc.http_status or status.HTTP_403_FORBIDDEN,
            detail={"message": str(exc), "code": exc.code},
        ) from exc

    await session.commit()
    # Read before the integration below, which rolls back when it fails and expires every loaded
    # row: the decision has committed and the answer must not depend on the merge (F426).
    # The whole evidence view, footprint and review included, as the operator's route answers
    # (F730, after F657). `id` and `review_state` stay where they were.
    from .spec import _evidence_views

    [answer] = await _evidence_views(
        session, actor.project_id, [evidence], latest_reviews={evidence.id: review}
    )
    requirement = await session.get(SpecRequirement, evidence.requirement_id)
    announced = {
        "evidence": evidence.id,
        "requirement": requirement.identifier if requirement is not None else None,
    }
    # Both routes, or the granted agent's acceptance — which is the whole point of the grant —
    # merges nothing. The actor is the agent that decided, not `operator()`: the integration
    # happened because of *that* decision, and a record naming the operator for it would be a false
    # account of who caused it. `retry_integration` takes a `task_transitions.Actor`, which is a
    # different type from the `spec_lifecycle.Actor` the decision was made with.
    from ... import task_integration
    from ...task_transitions import run_actor

    await task_integration.integrate_what_was_waiting_for_this_evidence(
        session, evidence, run_actor(actor.run_id, actor.agent)
    )
    # A task closed as already built is approved once its last piece is accepted, whoever decided
    # it (`every-task-can-always-be-moved-on` FR-6).
    from ... import already_built

    approved = await already_built.approve_what_was_waiting_for_this_evidence(
        session, announced["evidence"], actor.agent
    )
    if approved is not None:
        answer["approved_task"] = approved
        await sse_manager.broadcast(
            actor.project_id, "task_updated", {"id": approved, "status": "approved"}
        )
    await run_divergence.release_held_review(session, held_review)
    # After the integration, and from the values read before it: the operator's screen shows this
    # piece, and an agent's decision moved it exactly as the operator's own would.
    await sse_manager.broadcast(actor.project_id, "spec_updated", announced)
    return answer


class SpecDocumentRename(RequestModel):
    """The document, and what it turned out to be about.

    `subject` is prose and the Hub derives the path from it. There is
    deliberately no destination field: path validation is the only control
    keeping a document from being written to an arbitrary location beneath
    `spec/`, and a rename accepting a path would put the least trusted caller in
    the system behind that one guard.
    """

    path: str = Field(max_length=255)
    subject: str = Field(max_length=512)


#: What `read_spec_document`'s `include` accepts (`a-specification-is-read-in-results-that-fit` D2):
#: the default view, the outline, everything, or one section by name -- every name a truncated read
#: can put in `omitted_sections` is requestable. The MCP tool restates these and a test holds them
#: equal (`test_mcp_tool_schemas.py`).
READ_INCLUDE_VALUES = (
    "requirements",
    "outline",
    "full",
    "design",
    "tasks",
    "algorithms",
    "evidence",
    "lifecycle",
    "delivery",
    "summary",
    "problem",
    "scope",
    "open_questions",
    "waiting",
)
_READ_SECTIONS = ("design", "tasks", "algorithms", "evidence", "lifecycle", "delivery")
_READ_PREAMBLE = ("summary", "problem", "scope", "open_questions")
_DOCUMENT_ID_RE = re.compile(r"spdoc-[0-9a-f]+")
_OUTLINE_KEYS = ("identifier", "key", "modal", "statement", "state")


@router.get("/spec/documents")
async def read_spec_document(
    path: str = Query(..., max_length=255),
    include: str = Query("requirements", pattern="^(" + "|".join(READ_INCLUDE_VALUES) + ")$"),
    identifiers: str = Query("", max_length=8000),
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Read the specification an agent was told to implement.

    Documents are written into the *project* directory, while a working agent's checkout is an
    isolated one branched before the document existed. The turn context hands an agent a path and a
    phase and no content, so until this route existed an implementing agent was told which document
    governed it and had no way to open it — and implemented from another agent's paraphrase instead,
    with no way for anyone to detect divergence from what was approved.

    A query parameter rather than a path segment, mirroring the operator's `GET /project/spec`: an
    agent-supplied path then cannot be reinterpreted as extra routing.

    Readable in **every phase**. Reading is not authoring, and every gate in this area governs
    writing or approving. A reviewer needs a document being written and a builder needs an approved one;
    a refusal that depends on state is one an agent concludes it does not have at all.

    **Bounded** (`a-specification-is-read-in-results-that-fit`, F363): the whole response is fitted
    to `spec_reading.READ_BUDGET_CHARS`, and what was left out is named with the call that reads it
    (`identifiers=`, `include=<section>`). A read naming `identifiers` leaves the preamble out. A
    document id (`spdoc-…`) is accepted where the path goes.
    """
    from ... import project_workspace, spec_documents, spec_lifecycle, spec_reading
    from ...db.models import SpecDocument, SpecRequirement
    from ...spec_manifest import SpecPathError, validate_spec_path

    by_id = _DOCUMENT_ID_RE.fullmatch(path) is not None
    if not by_id:
        try:
            resolved = validate_spec_path(path)
        except SpecPathError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    try:
        workspace = await project_workspace.resolve_project_workspace(session, actor.project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if by_id:
        # Scoped to the caller's project, and an id from elsewhere reads exactly like an unknown
        # one, so this does not say which ids exist in other projects (D4).
        document = (
            await session.execute(
                select(SpecDocument).where(
                    SpecDocument.id == path, SpecDocument.project_id == actor.project_id
                )
            )
        ).scalar_one_or_none()
        if document is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"no specification document {path}.",
            )
        resolved = document.path
    else:
        document = await spec_lifecycle.get_document(session, actor.project_id, resolved)
        if document is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"no specification document at {resolved}.",
            )

    # D6: the path is the stored row's, not the caller's, so a file that cannot be read is a state
    # conflict, never a 500 (the operator's `GET /project/spec` answers `OSError` the same way).
    try:
        content = spec_documents.read_document(workspace, document.path)
    except (OSError, UnicodeDecodeError, project_workspace.ProjectPathError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"the document's file could not be read: {exc}",
        ) from exc
    if content is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"the document at {resolved} is registered but its file is missing.",
        )

    # FR-16: this conversation now holds this version, and its next save is based on it.
    from ... import spec_basis

    spec_basis.note(
        document.id,
        await spec_basis.holder(session, actor.run_id),
        spec_documents.content_version(content),
    )
    payload = spec_documents.parse_stored(content)
    rows = (
        (
            await session.execute(
                select(SpecRequirement).where(SpecRequirement.document_id == document.id)
            )
        )
        .scalars()
        .all()
    )
    from ... import spec_criterion_confirmations

    requirements, diagnostics = spec_reading.requirement_view(
        payload, list(rows), await spec_criterion_confirmations.rows_for(session, document)
    )

    named = [name.strip() for name in identifiers.split(",") if name.strip()]
    if named:
        # D3: an identifier, or the key of a requirement that has none; route order is kept.
        wanted = set(named)
        requirements = [
            row
            for row in requirements
            if row.get("identifier") in wanted or (row.get("key") in wanted)
        ]
        found = {row.get("identifier") for row in requirements} | {
            row.get("key") for row in requirements
        }
    if include == "outline":
        requirements = [{key: row.get(key) for key in _OUTLINE_KEYS} for row in requirements]

    view = {
        "id": document.id,
        "path": document.path,
        "title": document.title,
        "kind": document.kind,
        # Returned rather than enforced, so an agent can judge how settled this is instead of
        # guessing — or being refused and concluding the capability is absent.
        "phase": document.phase,
        # What the operator reads: an approved change is approved, building or done (F1089).
        "display_phase": await spec_lifecycle.display_phase(session, document),
        "explore_closed": document.explore_closed_at is not None,
        "step": document.step,
        "size": document.size,
        "updated_at": document.updated_at.isoformat() if document.updated_at else None,
        "summary": (payload or {}).get("summary"),
        "problem": (payload or {}).get("problem"),
        "scope": (payload or {}).get("scope"),
        "requirements": requirements,
        "open_questions": (payload or {}).get("open_questions"),
        "diagnostics": diagnostics,
    }
    # The operator's build, apart from `delivery` (`agents-read-the-build`): the running build and
    # the most recent ended one, from the build rows rather than the file's copy of them.
    if document.kind == "change-spec":
        from ... import builds

        view["build"] = builds.split_builds(await builds.document_builds(session, document.id))
    # A roadmap's slices, and the roadmap slice a change document specifies (C1a D7). Only when
    # present, so a document that is neither reads exactly as before.
    for planned in ("slices", "roadmap"):
        if (payload or {}).get(planned):
            view[planned] = payload[planned]
    # `a-change-names-the-capabilities-it-changes`: what a change names and where it was folded,
    # and a capability's open changes (FR-6) -- the same list the operator's spec list shows.
    from ... import spec_capability_links

    if document.kind == "change-spec":
        view["capabilities"] = spec_capability_links.named(payload)
        view["folded_into"] = await spec_capability_links.folded_into(session, document)
    elif document.kind == "system-map":
        # The capabilities the map proposes, and each one's draft (no-specs start FR-8, FR-12).
        view["capabilities"] = spec_capability_links.named(payload)
        view["proposed_capabilities"] = await spec_capability_links.map_drafts(
            session, workspace, actor.project_id, view["capabilities"]
        )
    elif document.kind == "capability" and include in ("waiting", "full"):
        view["waiting_changes"] = await spec_capability_links.waiting_for(
            session, workspace, actor.project_id, document.path
        )
        view["waiting_count"] = len(view["waiting_changes"])
    # F29. This route's own docstring, four paragraphs up, ends on "with no way for anyone to
    # detect divergence from what was approved" — and until now that was still true of the content
    # it serves. `spec_lifecycle.divergence` had one caller, on the save path, so a document edited
    # directly on disk was handed to every reader unmarked. Both halves are already in hand here,
    # so the check costs nothing extra.
    #
    # Told to the agent rather than refused. An agent reading a diverged document may still have
    # good reason to proceed; one that does not know it is reading unapproved bytes cannot judge
    # that at all, which is the whole failure.
    drift = spec_lifecycle.divergence(document, content)
    if drift is not None:
        recorded_digest, found_digest = drift
        view["diverged"] = True
        view["divergence"] = {
            "recorded": recorded_digest,
            "found": found_digest,
            "detail": (
                "This document's file was changed outside the Hub, so what you are reading is not "
                "what was submitted — and, if it is approved, not what was approved. Treat its "
                "requirements as unconfirmed and say so rather than building on them silently."
            ),
        }
    else:
        view["diverged"] = False
    section = include if include in _READ_SECTIONS or include in _READ_PREAMBLE else None
    if named:
        # A continuation or a targeted read: the preamble was offered by the first read, and
        # re-sending it on every continuation is what would make the read count unbounded.
        for name in _READ_PREAMBLE:
            view.pop(name, None)
        view["unknown_identifiers"] = [name for name in named if name not in found]
    elif section is not None:
        # One section read on its own, the way `omitted_sections` says to read it.
        for name in _READ_PREAMBLE:
            if name != section:
                view.pop(name, None)
        view.pop("requirements", None)
        view[section] = (payload or {}).get(section)
    elif include == "full":
        for extra in _READ_SECTIONS:
            view[extra] = (payload or {}).get(extra)
    elif include == "waiting":
        # The waiting list on its own, with the document's identity: no preamble, no requirements.
        for name in _READ_PREAMBLE:
            view.pop(name, None)
        view.pop("requirements", None)
    if len(json.dumps(view)) <= spec_reading.READ_BUDGET_CHARS:
        return view
    # D7: too large for one tool result on any access path (the shell spills at 30,000), so the
    # whole read goes into a file in the agent's own workspace, which its file-reading tool pages
    # through. The bounded inline read (D2) remains where there is no workspace to write into.
    run = await session.get(Run, actor.run_id)
    if run is not None and run.workspace_dir:
        suffix = "selection" if named else include
        written = await asyncio.to_thread(
            spec_reading.write_read, view, run.workspace_dir, name=f"{document.id}.{suffix}.md"
        )
        if written is not None:
            relative, absolute, lines, chars = written
            return spec_reading.written_answer(
                view, relative=relative, absolute=absolute, lines=lines, chars=chars
            )
    return spec_reading.fit_view(view, named=section)


# The kinds an agent may begin (C1a D5, `agent-document-creation`). A capability document is created
# directly in its current phase and is refused to agents at write, so creating one would succeed and
# then never be fillable; the corpus kinds describe the project rather than contribute to it.
AGENT_CREATABLE_KINDS = ("change-spec", "roadmap")


@router.post("/spec/documents/create", status_code=status.HTTP_201_CREATED)
async def create_spec_document(
    body: SpecDocumentCreate,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Start an exploration, so an agent that needs a document keeps working instead of stopping.

    Reuses `POST /project/documents`' own creation path rather than branching it: the route mints
    a placeholder path that nothing occupies (design D1, `agent-created-documents`), so there is
    nothing for this write to render over. A `change-spec` unless the agent asks for a `roadmap`
    (C1a D5), always at `exploring`, the one phase an empty document can start in. Any other kind
    is refused, naming the two an agent may begin.

    No `path` is accepted, deliberately: deriving it here would let the least trusted caller in
    the system name where a write lands (design D2). The path arrives second, once
    `rename_spec_document` gives the document a name that means something.
    """
    from ... import project_workspace, spec_journey, spec_lifecycle, spec_naming, spec_service
    from .spec import SCHEMA_VERSION, UNTITLED

    kind = body.kind or "change-spec"
    if kind not in AGENT_CREATABLE_KINDS:
        raise HTTPException(
            status_code=422,
            detail={
                "message": (
                    f"an agent may create a change-spec or a roadmap document, not {kind!r}; a "
                    "capability document is the operator's to start"
                ),
                "code": "kind_not_creatable",
            },
        )

    try:
        workspace = await project_workspace.resolve_project_workspace(session, actor.project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    try:
        path = await spec_service.mint_document_path(session, actor.project_id, workspace)
    except spec_naming.NamingExhaustedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(exc), "code": "naming_exhausted"},
        ) from exc

    try:
        document = await spec_lifecycle.create_document(
            session,
            actor.project_id,
            path,
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
            title=body.title or "",
            kind=kind,
        )
    except spec_lifecycle.PhaseError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(exc), "code": exc.code},
        ) from exc

    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": document.kind,
        "title": body.title or UNTITLED,
    }
    created = await spec_service.save_document(
        session,
        workspace,
        document,
        payload,
        actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
    )
    await session.commit()
    # FR-16: the creating conversation holds the scaffold it wrote.
    from ... import spec_basis

    spec_basis.note(document.id, await spec_basis.holder(session, actor.run_id), created.version)
    await sse_manager.broadcast(
        actor.project_id, "spec_updated", {"path": document.path, "phase": document.phase}
    )
    answer: Dict[str, Any] = {"path": document.path, "phase": document.phase}
    if spec_journey.has_journey(document):
        # The same text a turn bound to this document renders, so the agent starts the journey in
        # the turn that created it rather than the next (FR-6).
        steps = await spec_journey.project_steps(session, actor.project_id)
        answer.update(
            step=document.step,
            size=document.size,
            journey=spec_journey.journey(document.size, steps),
            instructions=spec_journey.duty(
                document.step,
                steps,
                size=document.size,
                roster=await spec_journey.open_roster(session, actor.project_id),
                pools=await spec_journey.open_pools(session, actor.project_id),
            ),
        )
    return answer


async def _search_subject(session: AsyncSession, project_id: str, payload: Any) -> str:
    """The subject the requirements step's vault search names; "" when it cannot be read."""
    if not isinstance(payload, dict):
        return ""
    from ... import project_workspace

    try:
        workspace = await project_workspace.resolve_project_workspace(session, project_id)
        return _vault_search_subject(workspace, payload)
    except (project_workspace.ProjectWorkspaceError, OSError, ValueError):
        return ""


@router.post("/spec/documents/rename")
async def rename_spec_document(
    body: SpecDocumentRename,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Rename a document once the interview has established what it is about."""
    from ... import project_workspace, spec_lifecycle, spec_service
    from ...spec_manifest import SpecPathError, validate_spec_path

    try:
        path = validate_spec_path(body.path)
    except SpecPathError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    try:
        workspace = await project_workspace.resolve_project_workspace(session, actor.project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    document = await spec_lifecycle.get_document(session, actor.project_id, path)
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no specification document at {path}.",
        )

    # FR-16: a rename rewrites the file's title, and is this conversation's own write, so a copy
    # it held of the document before the rename is still the one its next save is based on.
    from ... import spec_basis, spec_documents

    holder = await spec_basis.holder(session, actor.run_id)
    held = spec_basis.based_on(document.id, holder)
    before = spec_documents.content_version(spec_documents.read_document(workspace, document.path))
    try:
        result = await spec_service.rename_document(
            session,
            workspace,
            document,
            body.subject,
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
        )
    except spec_service.SaveRefusedError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": str(exc), "code": exc.code, "field": exc.field_path},
        ) from exc

    await session.commit()
    if held == before:
        spec_basis.note(
            document.id,
            holder,
            spec_documents.content_version(spec_documents.read_document(workspace, result.path)),
        )
    await sse_manager.broadcast(
        actor.project_id,
        "spec_updated",
        {
            "path": result.path,
            "previous_path": result.previous_path,
            "phase": document.phase,
        },
    )
    return {"path": result.path, "previous_path": result.previous_path}


class SpecStepAdvance(RequestModel):
    """Move the document on its journey: to the next step, or to a named one."""

    path: str = Field(max_length=255)
    to: Optional[str] = Field(default=None, max_length=48)


class SpecSizeRecord(RequestModel):
    """The work's size, and why."""

    path: str = Field(max_length=255)
    size: str = Field(max_length=16)
    reason: str = Field(default="", max_length=2000)


async def _journey_document(session: AsyncSession, project_id: str, raw_path: str):
    """The change document a journey call names, with its payload, or the refusal that says why."""
    from ... import project_workspace, spec_documents, spec_journey, spec_lifecycle
    from ...spec_manifest import SpecPathError, validate_spec_path

    try:
        path = validate_spec_path(raw_path)
    except SpecPathError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    document = await spec_lifecycle.get_document(session, project_id, path)
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no specification document at {path}."
        )
    if not spec_journey.has_journey(document) or document.phase != spec_lifecycle.EXPLORING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{path} is a {document.kind} in {document.phase}; only an exploring change "
            "document is written step by step.",
        )
    payload = None
    steps = spec_journey.BUILT_IN
    try:
        workspace = await project_workspace.resolve_project_workspace(session, project_id)
        steps = spec_journey.load(workspace)
        payload = spec_documents.read_payload(workspace, path)
    except (project_workspace.ProjectWorkspaceError, OSError, ValueError):
        payload = None
    return document, payload, steps


async def _write_journey(session: AsyncSession, project_id: str, document) -> None:
    """FR-10: the stored file's hub block carries a journey move in the same request.

    The row is the authority, so a file that cannot be rewritten does not undo the move.
    """
    from ... import project_workspace, spec_service

    try:
        workspace = await project_workspace.resolve_project_workspace(session, project_id)
        await spec_service.rerender_phase(session, workspace, document)
    except (project_workspace.ProjectWorkspaceError, OSError, ValueError):
        return


@router.post("/spec/documents/advance")
async def advance_spec_step(
    body: SpecStepAdvance,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Move the document to its next step, or a named one. Never refused for a missing output (D3):
    the answer names what the step left empty, and carries the new step's instructions."""
    from ... import spec_journey, spec_lifecycle

    document, payload, steps = await _journey_document(session, actor.project_id, body.path)
    left = document.step
    gaps = spec_journey.missing(left, payload, document.size)
    try:
        # A step the project removed has no next one (FR-8): only a named target leaves it.
        target = body.to or spec_journey.next_step(document.size, left, steps)
        if target is None:
            return {
                "path": document.path,
                "step": left,
                "previous_step": left,
                "size": document.size,
                "journey": spec_journey.journey(document.size, steps),
                "missing": gaps,
                "instructions": "",
                "message": f"{left} is the last step of this journey. Report the document ready "
                "for the operator to approve only when the latest save's ready_to_approve is "
                "true; otherwise fix or acknowledge each open gap and save again.",
            }
        await spec_journey.set_step(
            session,
            document,
            target,
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
            steps=steps,
        )
    except spec_journey.JourneyError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": str(exc), "code": exc.code, "field": "to"},
        ) from exc
    await _write_journey(session, actor.project_id, document)
    await session.commit()
    await sse_manager.broadcast(
        actor.project_id, "spec_updated", {"path": document.path, "phase": document.phase}
    )
    return {
        "path": document.path,
        "step": target,
        "previous_step": left,
        "size": document.size,
        "journey": spec_journey.journey(document.size, steps),
        "missing": gaps,
        "instructions": spec_journey.duty(
            target,
            steps,
            size=document.size,
            roster=await spec_journey.open_roster(session, actor.project_id),
            pools=await spec_journey.open_pools(session, actor.project_id),
            problem_written=bool((payload or {}).get("problem")),
            subject=await _search_subject(session, actor.project_id, payload),
        ),
        "message": f"moved from {left} to {target}"
        + (f"; {left} left empty: {', '.join(gaps)}" if gaps else ""),
    }


@router.post("/spec/documents/size")
async def set_spec_size(
    body: SpecSizeRecord,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Record the work's size and why; the journey follows it from the next step on."""
    from ... import spec_journey, spec_lifecycle

    document, _, steps = await _journey_document(session, actor.project_id, body.path)
    try:
        await spec_journey.set_size(
            session,
            document,
            body.size,
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
            reason=body.reason,
            steps=steps,
        )
    except spec_journey.JourneyError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": str(exc), "code": exc.code, "field": "size"},
        ) from exc
    await _write_journey(session, actor.project_id, document)
    await session.commit()
    await sse_manager.broadcast(
        actor.project_id, "spec_updated", {"path": document.path, "phase": document.phase}
    )
    return {
        "path": document.path,
        "size": document.size,
        "step": document.step,
        "journey": spec_journey.journey(document.size, steps),
    }


class SpecDocumentSubmission(RequestModel):
    """A payload plus the document it belongs to.

    The document must already exist — call `create_spec_document` first if you
    don't have one yet. There is deliberately no phase or approval field here:
    checking and approving are the operator's, and the tool surface offers no
    way to approve.
    """

    path: str = Field(max_length=255)
    document: Any


class SpecAmendment(RequestModel):
    """One amendment to an approved document: applied by a run testing one of its tasks
    (`a-tester-drives-the-built-product-and-keeps-the-spec-true`), proposed by an author or the
    running build's lead (`amendments-main-watch-and-the-next-slice`)."""

    path: str = Field(max_length=255)
    op: str = Field(max_length=32)
    reason: Optional[str] = Field(default=None, max_length=2000)
    how_to_check: Optional[str] = Field(default=None, max_length=2000)
    criterion: Optional[str] = Field(default=None, max_length=128)
    requirement: Optional[str] = Field(default=None, max_length=128)
    task: Optional[Dict[str, Any]] = None
    change: Optional[Dict[str, Any]] = None


class CannotSatisfyReport(RequestModel):
    """A criterion the run's task cannot satisfy as written, and why."""

    path: str = Field(max_length=255)
    criterion: str = Field(max_length=128)
    reason: str = Field(max_length=2000)


async def _amendable_document(session: AsyncSession, actor: AgentActor, raw_path: str):
    from ... import project_workspace, spec_lifecycle
    from ...spec_manifest import SpecPathError, validate_spec_path

    try:
        path = validate_spec_path(raw_path)
    except SpecPathError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    try:
        workspace = await project_workspace.resolve_project_workspace(session, actor.project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    document = await spec_lifecycle.get_document(session, actor.project_id, path)
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no specification document at {path}"
        )
    return workspace, document


def _amendment_refused(exc) -> HTTPException:
    return HTTPException(
        status_code=exc.status,
        detail={"message": str(exc), "code": exc.code, "field": exc.field},
    )


class ReconcileRecord(RequestModel):
    """A reconcile result: the gaps between an approved change and its code."""

    path: str = Field(max_length=255)
    summary: str = Field(max_length=2000)
    gaps: List[Dict[str, Any]] = Field(default_factory=list)


@router.post("/spec/documents/reconcile", status_code=status.HTTP_201_CREATED)
async def record_reconcile(
    body: ReconcileRecord,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Record what reconciling a change with its code found. Recorded with this run; changes nothing."""
    from ... import spec_lifecycle, spec_reconcile

    workspace, document = await _amendable_document(session, actor, body.path)
    try:
        result = await spec_reconcile.record(
            session,
            workspace,
            document,
            summary=body.summary,
            gaps=body.gaps,
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
        )
    except spec_reconcile.ReconcileRefused as exc:
        raise HTTPException(
            status_code=exc.status,
            detail={"message": str(exc), "code": exc.code, "field": exc.field},
        ) from exc
    await session.commit()
    await sse_manager.broadcast(
        actor.project_id, "spec_updated", {"path": document.path, "phase": document.phase}
    )
    return result


@router.post("/spec/documents/amend", status_code=status.HTTP_201_CREATED)
async def amend_spec_document(
    body: SpecAmendment,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Amend an approved document. A test turn's amendment is applied at once, recorded not
    reviewed; an author's (a content save before approval) or the running build's lead's is
    proposed, and waits for the operator to accept or decline it. Anyone else is refused 403."""
    from ... import spec_amendments, spec_lifecycle

    workspace, document = await _amendable_document(session, actor, body.path)
    try:
        result = await spec_amendments.amend(
            session,
            workspace,
            document,
            op=body.op,
            reason=body.reason,
            how_to_check=body.how_to_check,
            criterion=body.criterion,
            requirement=body.requirement,
            task=body.task,
            change=body.change,
            # Identity is the run's, never the request body's.
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
        )
    except spec_amendments.AmendmentRefused as exc:
        raise _amendment_refused(exc) from exc
    await session.commit()
    await sse_manager.broadcast(
        actor.project_id, "spec_updated", {"path": document.path, "phase": document.phase}
    )
    return result


class SpecTidyAct(RequestModel):
    """One tidy act (`spec_tidy`, `an-agent-the-operator-trusts-can-tidy-the-specs`). `op` is one of
    `spec_tidy.OPS`; the other fields are the op's, and an op ignores the ones it does not take.
    `reason` may arrive empty so the refusal says `reason_required` rather than a schema error."""

    path: str = Field(max_length=255)
    op: str = Field(max_length=32)
    reason: str = Field(default="", max_length=2000)
    # fold, and create_capability's fold_from
    capability: Optional[str] = Field(default=None, max_length=255)
    items: Optional[List[Dict[str, Any]]] = None
    retire: Optional[Any] = None
    retire_criteria: Optional[List[str]] = None
    algorithms: Optional[List[Dict[str, Any]]] = None
    retire_algorithms: Optional[List[str]] = None
    criteria: Optional[List[Dict[str, Any]]] = None
    # create_capability
    title: Optional[str] = Field(default=None, max_length=255)
    area: Optional[str] = Field(default=None, max_length=255)
    fold_from: Optional[str] = Field(default=None, max_length=255)
    # edit_capability
    requirement: Optional[str] = Field(default=None, max_length=128)
    statement: Optional[str] = Field(default=None, max_length=4000)
    code_wins: Optional[Dict[str, Any]] = None
    # supersede
    successor: Optional[str] = Field(default=None, max_length=255)
    # set_slice
    roadmap: Optional[str] = Field(default=None, max_length=255)
    slice: Optional[str] = Field(default=None, max_length=64)
    # set_capabilities
    changes: Optional[List[str]] = Field(default=None, max_length=64)
    creates: Optional[List[Dict[str, Any]]] = Field(default=None, max_length=64)


@router.post("/spec/documents/tidy")
async def tidy_spec_document(
    body: SpecTidyAct,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Apply one tidy act for an agent whose spec-admin switch is on, or refuse it with a `code`.

    Refused, writing nothing: `operators_act` (403) for the operator's own acts whatever the
    switch says, `spec_admin_off` (403), `reason_required` (422), `document_held` and `live_work`
    (409). An applied act answers `{ok: true, act_id, act, path}` and is listed for the operator.
    """
    from ... import project_workspace, spec_lifecycle, spec_tidy

    try:
        workspace = await project_workspace.resolve_project_workspace(session, actor.project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    fields = body.model_dump(exclude={"path", "op", "reason"}, exclude_none=True)
    try:
        result = await spec_tidy.tidy(
            session,
            workspace,
            actor.project_id,
            # Identity is the run's, never the request body's.
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
            path=body.path,
            op=body.op,
            reason=body.reason,
            fields=fields,
        )
    except spec_tidy.TidyRefusedError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=exc.status,
            detail={"ok": False, "code": exc.code, "reason": str(exc), "message": str(exc)},
        ) from exc
    await session.commit()
    for document in result.touched:
        await sse_manager.broadcast(
            actor.project_id, "spec_updated", {"path": document.path, "phase": document.phase}
        )
    return {
        "ok": True,
        "act_id": result.act_id,
        "act": result.act,
        "path": result.path,
        "detail": result.detail,
    }


@router.post("/spec/documents/cannot-satisfy", status_code=status.HTTP_201_CREATED)
async def report_cannot_satisfy(
    body: CannotSatisfyReport,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Record that a criterion cannot be satisfied as written; the operator decides what follows."""
    from ... import spec_amendments, spec_lifecycle

    workspace, document = await _amendable_document(session, actor, body.path)
    try:
        result = await spec_amendments.report_cannot_satisfy(
            session,
            workspace,
            document,
            criterion=body.criterion,
            reason=body.reason,
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
        )
    except spec_amendments.AmendmentRefused as exc:
        raise _amendment_refused(exc) from exc
    await session.commit()
    await sse_manager.broadcast(
        actor.project_id, "spec_updated", {"path": document.path, "phase": document.phase}
    )
    return result


class SpecGapAcknowledge(RequestModel):
    """An authoring agent leaving one gap open on purpose."""

    path: str = Field(max_length=255)
    code: str = Field(max_length=64)
    where: str = Field(max_length=255)
    reason: str = Field(max_length=10000)


@router.post("/spec/documents/acknowledge", status_code=status.HTTP_201_CREATED)
async def acknowledge_spec_gap(
    body: SpecGapAcknowledge,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Acknowledge one gap of a document you wrote, with a reason, instead of fixing it.

    Refused, writing nothing: no reason (422 `reason_required`), a refusal or a note (422), a gap
    the document does not report (404 `gap_not_reported`), `amendments_unreviewed` and
    `vault_warning`, which are the operator's to clear (403 `operator_only`), and a document you
    did not write (403 `not_the_author`).
    """
    from ... import spec_acknowledgements, spec_amendments, spec_lifecycle, spec_service

    workspace, document = await _amendable_document(session, actor, body.path)
    try:
        payload = spec_service._stored_payload(workspace, document)
        report = await spec_service.readiness(session, workspace, document, payload)
        recorded = await spec_acknowledgements.acknowledge(
            session,
            document,
            report,
            code=body.code,
            where=body.where,
            reason=body.reason,
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
            authors=await spec_amendments.authors(session, document),
        )
    except spec_service.SaveRefusedError as exc:
        raise HTTPException(
            status_code=422, detail={"message": str(exc), "code": exc.code}
        ) from exc
    except spec_acknowledgements.AcknowledgementRefusedError as exc:
        raise HTTPException(
            status_code=exc.status, detail={"message": str(exc), "code": exc.code}
        ) from exc
    await session.commit()
    # The list's cached ready_to_approve must not lag the acknowledgement (as the operator route).
    from .spec import _READY_VERDICTS

    _READY_VERDICTS.clear()
    await sse_manager.broadcast(
        actor.project_id, "spec_updated", {"path": document.path, "phase": document.phase}
    )
    return recorded


class CriterionConfirmation(RequestModel):
    """One criterion checked against the current code: new behaviour or a guard."""

    criterion: str = Field(max_length=128)
    kind: str = Field(max_length=16)


class CriteriaConfirmation(RequestModel):
    path: str = Field(max_length=255)
    confirmations: List[CriterionConfirmation] = Field(max_length=500)


async def _agent_not_operator(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    session: AsyncSession = Depends(get_session),
    request: Request = None,  # type: ignore[assignment]
) -> AgentActor:
    """The run's agent; an operator credential is refused 403 `agent_only` rather than 401, so
    the operator is told the act is an agent's (`existing-behaviour-is-caught-before-the-build`
    D3, D4). A credential that is neither stays 401."""
    from ...auth import _operator_from_credential

    if credentials is not None and credentials.credentials.startswith("aw_live_"):
        await _operator_from_credential(credentials.credentials, session)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message": "confirming acceptance criteria is an agent's act: an agent checks "
                "each criterion against the current code and records it",
                "code": "agent_only",
            },
        )
    return await get_agent_actor(credentials, session, request)


@router.post("/spec/documents/confirm-criteria")
async def confirm_acceptance_criteria(
    body: CriteriaConfirmation,
    actor: AgentActor = Depends(_agent_not_operator),
    session: AsyncSession = Depends(get_session),
):
    """Record that each named criterion was checked against the current code and is new
    behaviour or a guard (`existing-behaviour-is-caught-before-the-build` D4). All or none.

    Answers `{path, confirmed: [{criterion, kind, by, at}], unconfirmed: [key, ...]}`. Refused,
    writing nothing: 403 `agent_only` for the operator's credential, 404 for an unknown document,
    422 `criterion_unknown`, `confirmation_kind_unknown` and `confirmation_kind_mismatch`, and 409
    `document_not_exploring`, which the operator's reopening lifts.
    """
    from ... import spec_criterion_confirmations, spec_service

    workspace, document = await _amendable_document(session, actor, body.path)
    try:
        payload = spec_service._stored_payload(workspace, document)
        result = await spec_criterion_confirmations.confirm(
            session,
            document,
            payload,
            [entry.model_dump() for entry in body.confirmations],
            actor=actor.agent,
            run_id=actor.run_id,
        )
    except spec_service.SaveRefusedError as exc:
        raise HTTPException(
            status_code=422, detail={"message": str(exc), "code": exc.code}
        ) from exc
    except spec_criterion_confirmations.ConfirmationRefusedError as exc:
        raise HTTPException(
            status_code=exc.status, detail={"message": str(exc), "code": exc.code}
        ) from exc
    await session.commit()
    # The list's cached ready_to_approve must not lag the confirmation (as acknowledging).
    from .spec import _READY_VERDICTS

    _READY_VERDICTS.clear()
    await sse_manager.broadcast(
        actor.project_id, "spec_updated", {"path": document.path, "phase": document.phase}
    )
    return result


class PreMortemAnswerBody(RequestModel):
    """An answer to the newest written pre-mortem (`the-spec-process-uses-what-the-hub-already-knows`
    FR-4). `note` may arrive empty so the refusal says `note_required` rather than a schema error.
    """

    path: str = Field(max_length=255)
    firing: str = Field(default="", max_length=64)
    note: str = Field(default="", max_length=8000)
    finding: Optional[int] = None


@router.post("/spec/documents/pre-mortem/answer", status_code=status.HTTP_201_CREATED)
async def answer_pre_mortem(
    body: PreMortemAnswerBody,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """The author answers finding `finding` of the pre-mortem `firing`, or every unanswered one
    without it, with a note. Answers `{path, firing, answered, unanswered, total}`. Refused,
    recording nothing: 404 for an unknown document and `no_written_pre_mortem` when the document
    has no written pre-mortem at all; 409 `firing_not_newest` for any other firing, an unknown or
    missing one included, with `newest` naming the one to answer; 403 `not_author`; 422
    `note_required`, `note_too_long` and `finding_unknown`; 409 `nothing_unanswered`."""
    from ... import pre_mortem

    _, document = await _amendable_document(session, actor, body.path)
    try:
        result = await pre_mortem.answer(
            session,
            document,
            # Identity is the run's, never the request body's.
            agent=actor.agent,
            run_id=actor.run_id,
            firing=body.firing,
            note=body.note,
            finding=body.finding,
        )
    except pre_mortem.AnswerRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail()) from exc
    await session.commit()
    from .spec import _READY_VERDICTS

    _READY_VERDICTS.clear()
    await sse_manager.broadcast(
        actor.project_id, "spec_updated", {"path": document.path, "phase": document.phase}
    )
    return result


@router.post("/spec/documents")
async def submit_spec_document(
    body: SpecDocumentSubmission,
    actor: AgentActor = Depends(get_agent_actor),
    session: AsyncSession = Depends(get_session),
):
    """Store a submitted specification payload and return what still blocks its approval.

    Saving an incomplete document is not an error — a document under discussion is incomplete,
    and refusing it would make exploring impossible. `blocking` says what approval would refuse,
    exactly as the operator's Check reports it.
    """
    from ... import project_workspace, spec_lifecycle, spec_service
    from ...spec_manifest import SpecPathError, validate_spec_path

    try:
        path = validate_spec_path(body.path)
    except SpecPathError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    try:
        workspace = await project_workspace.resolve_project_workspace(session, actor.project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    document = await spec_lifecycle.get_document(session, actor.project_id, path)
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"no specification document at {path}. Call create_spec_document to start one, "
                "then rename_spec_document once you know its subject, before submitting again."
            ),
        )

    # FR-12: a task's builder or checker, or the delivery's agent, naming a folded agent is refused.
    from ... import agent_profiles

    submitted = body.document if isinstance(body.document, dict) else {}
    delivery = submitted.get("delivery")
    named = [
        entry.get(field)
        for entry in [*(submitted.get("tasks") or []), delivery]
        if isinstance(entry, dict)
        for field in ("builder", "checker", "agent")
    ]
    for name in dict.fromkeys(n for n in named if isinstance(n, str) and n.strip()):
        await agent_profiles.require_not_folded(session, actor.project_id, name.strip())

    # FR-16: the save is based on the version this conversation last read or saved, and is
    # refused when somebody else saved the document since.
    from ... import spec_basis

    holder = await spec_basis.holder(session, actor.run_id)
    try:
        result = await spec_service.save_document(
            session,
            workspace,
            document,
            body.document,
            # Identity is the run's, never the request body's.
            actor=spec_lifecycle.Actor(kind="agent", name=actor.agent, run_id=actor.run_id),
            based_on=spec_basis.based_on(document.id, holder),
        )
    except spec_service.SaveRefusedError as exc:
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT if exc.code == spec_service.DOCUMENT_CHANGED else 422
            ),
            detail={"message": str(exc), "code": exc.code, "field": exc.field_path},
        ) from exc

    await session.commit()
    spec_basis.note(document.id, holder, result.version)
    await sse_manager.broadcast(
        actor.project_id, "spec_updated", {"path": result.path, "phase": result.phase}
    )
    answer: Dict[str, Any] = {
        "path": result.path,
        "phase": result.phase,
        "identifiers": result.identifiers,
        "blocking": result.blocking,
        # F502: an agent read the call's success beside eight blocking findings as "ready".
        # F1124: and no gap Approve would list, which the warnings carry.
        # Ready means Approve would not stop: no refusal and no unacknowledged gap (FR-2).
        "ready_to_approve": result.ready_to_approve,
        "divergence": result.divergence,
        "warnings": result.warnings,
        "notes": result.notes,
        "acknowledged": result.acknowledged,
    }
    if result.step_moved is not None:
        # `agent-advances`: a save that holds a later step's output moves the step itself. Said
        # here with the new step's instructions, or its author stops (it was already placed) or
        # advances again (and skips the step it was placed at); both were seen in drive phase 3.
        answer["step_moved"] = await _save_moved_step(
            session, actor.project_id, workspace, result.step_moved, document.size, body.document
        )
    return answer


async def _save_moved_step(
    session: AsyncSession,
    project_id: str,
    workspace: Any,
    move: Dict[str, Optional[str]],
    size: Optional[str],
    payload: Any,
) -> Dict[str, Any]:
    """What a save that moved the document's step tells its author: the move and the instructions
    of the step it now stands at, as `advance_spec_step` would return them."""
    from ... import spec_journey

    steps = spec_journey.load(workspace)
    target = move.get("to")
    return {
        "from": move.get("from"),
        "to": target,
        "instructions": spec_journey.duty(
            target,
            steps,
            size=size,
            roster=await spec_journey.open_roster(session, project_id),
            pools=await spec_journey.open_pools(session, project_id),
            problem_written=bool(payload.get("problem")) if isinstance(payload, dict) else False,
            subject=_vault_search_subject(workspace, payload) if isinstance(payload, dict) else "",
        ),
        "message": f"this save moved the document from {move.get('from')} to {target}, because "
        f"it already holds what the steps before {target} produce. Do not call "
        f"advance_spec_step for this move: that would leave {target} unworked. Follow these "
        f"instructions for {target} now, in this run, and say in your reply that the document "
        f"is at {target}.",
    }
