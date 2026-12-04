"""Project-scoped agent chat endpoints.

Returns the merged conversation timeline for one agent (task 8.3): operator
input, the agent's own output, and agent-to-agent traffic in both
directions. Every entry is placed by its recorded association — a delivered
queue entry's `Run`, an output's `session_id`, a message's `session_id` — never
inferred from timestamp proximity to other rows (spec: "Attribution is
recorded, not inferred").

Undelivered (still-queued) entries are appended regardless of which session
was requested: they have no session yet, since they will be delivered into
whichever turn drains them next (spec: "Queued entries are visible before
delivery").
"""

import asyncio
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Set, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ... import conversation_document
from ...agent_roster import require_known_agent
from ...auth import get_operator, get_project
from ...checkpoint_cutover import handover_of
from ...context_readings import context_reading_by_conversation
from ...conversations import (
    ARCHIVED_BY_OPERATOR,
    archivable,
    archive,
    backfill_titles,
    conversation_attention,
    get_conversation_by_id,
    last_activity,
    operator_thread_ids,
    unarchive,
)
from ...db.engine import get_session
from ...db.models import (
    CONVERSATION_TITLE_MAX_LENGTH,
    Agent,
    AgentOutput,
    AIJob,
    Conversation,
    InboundQueueEntry,
    JobRun,
    Loop,
    Message,
    OperatorCredential,
    Project,
    Run,
    Runner,
    SettingsProposal,
)
from ...runner_provider import has_provider
from ...schemas.agents import RunFacts, fit_run_error
from ...schemas.common import RequestModel
from ...sse import sse_manager
from ...usage_windows import claude_billing_by_conversation
from ...worker import model_is_declared

router = APIRouter(prefix="/agent", tags=["agent-chat"])

# Project-scoped rather than agent-scoped: navigation renders every agent's conversations at once,
# so one request beats one per expanded agent — no waterfall when an agent expands, and the
# archived count arrives with the rows rather than needing a second call to be countable.
conversations_router = APIRouter(prefix="/conversations", tags=["conversations"])
# Instance-level: several projects' listings at once, for the rail (`list_sidebar_conversations`).
instance_conversations_router = APIRouter(prefix="/conversations", tags=["conversations"])

TimelineEntryKind = Literal[
    "operator_input", "agent_output", "inbound_peer", "outbound_peer", "settings_proposal"
]


class TimelineEntry(BaseModel):
    id: str
    kind: TimelineEntryKind
    content: str
    timestamp: datetime
    #: `abandoned` is the third state because the input is gone and only this says so: the Hub
    #: gave up delivering it (`inbound_queue.DELIVERY_ATTEMPT_LIMIT`) and marked the row
    #: `withdrawn`, which a queued-only timeline dropped from the thread entirely — leaving a
    #: dropped message and a delivered one looking identical to the operator (F87).
    delivery_state: Literal["delivered", "queued", "abandoned"] = "delivered"
    # The *other* agent's name — set for inbound_peer/outbound_peer only.
    participant: Optional[str] = None
    # outbound_peer only. Nullable — `subject` is required by `send_message` going forward, but
    # the column predates that requirement, so an older row has none.
    subject: Optional[str] = None
    # agent_output only.
    output_kind: Optional[
        Literal["text", "thinking", "tool_use", "tool_result", "status", "diagnostic", "error"]
    ] = None
    payload: Optional[Dict[str, Any]] = None
    run_id: Optional[str] = None
    sequence: Optional[int] = None
    # operator_input/inbound_peer only.
    hop_depth: Optional[int] = None
    hop_budget_exceeded: Optional[bool] = None
    #: Why the Hub stopped trying, verbatim from the row. Set only with
    #: `delivery_state == "abandoned"` — an operator withdrawal reaches the same `withdrawn`
    #: state and carries no reason, which is what distinguishes the two.
    abandoned_reason: Optional[str] = None
    #: settings_proposal only: the proposal this entry places in the conversation, at its
    #: `created_at` (`agents-propose-settings-changes-the-operator-edits-and-applies`, D5). The
    #: card reads the proposal itself from the project's settings-proposals list.
    proposal_id: Optional[str] = None


ConversationAttention = Literal["running", "waiting", "idle"]


class ConversationLoop(BaseModel):
    """Which loop's firing created this conversation, for the row that lists it.

    A loop firing starts a *new* conversation every time (task 8.1 refuses `session_mode="resume"`
    for a loop), so an agent's conversation list fills with threads nobody typed and nothing
    distinguishes them from the ones somebody did. `label` is the loop's job name — the same
    pairing `LoopSummary.label` already uses, so a marker here and the loops index name the same
    loop the same way.
    """

    id: str
    label: str


class ConversationResponse(BaseModel):
    id: str
    agent: str
    provider_session_id: Optional[str]
    lifecycle: str
    # Null until the conversation's first message names it. A surface listing a titleless
    # conversation labels it as new — never by `id`.
    title: Optional[str] = None
    title_set_by_operator: bool = False
    origin: str = "operator"
    # Set only when a *loop* firing created this conversation. `origin == "job"` alone cannot
    # say so — a plain scheduled job has the same origin and no loop — so this is null there,
    # and the row shows no loop marker.
    loop: Optional[ConversationLoop] = None
    # How full *this* conversation's context is — not its agent's.
    #
    # `AgentSummary.context_usage` reports one reading per agent, the newest across all of that
    # agent's threads. The composer is conversation-scoped, so reading the agent's value showed
    # whichever conversation last reported, in every conversation. Measured on the trial Hub
    # 2026-08-19: agent `verifier` had three conversations reading 18.56%, 16.6% and 15.9%, and
    # all three composers showed 15.9%.
    #
    # Null when this conversation has produced no reading yet. Deliberately not falling back to
    # the agent's — that fallback is the bug.
    context_usage: Optional[Dict[str, Any]] = None
    # Whether this conversation needs the operator, without opening it. "waiting" outranks
    # "running" — a run blocked on a question is running, but stopping for the operator is the
    # part they have to see.
    attention: ConversationAttention = "idle"
    # Where this conversation stands with its checkpoint threshold: null, "due" or "dismissed".
    # The conversation surface reads it to decide whether to warn.
    checkpoint_warning: Optional[str] = None
    # The checkpoint the operator started this conversation from, or null (`checkpoint_start.py`).
    started_from_checkpoint_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    archived_at: Optional[datetime] = None
    # Control id -> value (e.g. {"model": "claude-opus-5", "effort": "high"}). None/empty
    # means the conversation inherits its agent's runner and the catalog's control defaults —
    # this is what the composer reads to show the values the next message will use.
    runtime_overrides: Optional[Dict[str, str]] = None
    # True when the stored override's model is one the agent's runner's catalog no longer declares:
    # it keeps working (fix-D5 wpc3-b) and the composer names it "unrecognised", as a runner's is.
    model_unrecognised: bool = False
    # The CLI the conversation's latest run launched on, or null before a run recorded one
    # (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-its-pool`, FR-9): a started chat
    # chooses only among its pool's entries on that CLI, and the composer greys out the rest.
    started_cli: Optional[str] = None
    # How this conversation's latest Claude turn was billed: "subscription", "api_key", "overage",
    # or null when it has no Claude turn or none recorded it (spend-units). The context gauge
    # shows usage-window bars only for subscription and overage.
    claude_billing: Optional[str] = None
    # The task this thread is about, if it is about one. Every turn here binds to it and is checked
    # at its end — which is what the composer has to be able to show, and what the operator has to
    # be able to let go of.
    task_id: Optional[str] = None
    # Whether this is one of the operator's threads: they wrote in it, or it was cut over from
    # one they did (`conversations.operator_thread_ids`, profiles-threads-and-builds-everywhere D1).
    operator_thread: bool = False
    # The newest message or run in it, or its creation when it has neither: what a thread list
    # orders by. Not `updated_at`, which a rename or an archive also moves.
    last_activity_at: Optional[datetime] = None


class ConversationRenameRequest(RequestModel):
    title: str


class ProjectConversationsResponse(BaseModel):
    """Every conversation the rail draws, plus what it needs to offer the archive.

    `archived_count` is here rather than derivable from `conversations`, because the list
    excludes archived rows by default — a "Show archived (N)" control cannot state N from a
    response that omitted them.
    """

    conversations: List[ConversationResponse]
    archived_count: int
    # The same count broken down per agent, because the agent row's menu offers "Show archived
    # (N)" for that agent alone. Only agents with at least one archived conversation appear.
    archived_by_agent: Dict[str, int] = {}


class ChatHistoryResponse(BaseModel):
    conversation_id: Optional[str] = None
    session_id: Optional[str]
    agent: str
    entries: List[TimelineEntry]
    # How every run named by `entries` went, keyed by run id. Here rather than read off the
    # agent timeline route because that route answers about a fixed window of recent events,
    # and a conversation's turns are not that window: a conversation whose runs have aged out
    # of it renders every turn outcomeless (F274). The map is keyed to the same query that
    # produced `entries`, so it cannot disagree with them.
    #
    # `RunFacts` is imported rather than re-declared (design D7): two shapes for one concept is
    # how a boundary rename gets applied to only one of them.
    runs: Dict[str, RunFacts] = Field(default_factory=dict)


def _queue_entry_to_timeline(
    entry: InboundQueueEntry, hop_budget: Optional[int], *, delivered: bool
) -> TimelineEntry:
    kind: TimelineEntryKind = (
        "operator_input" if entry.origin_type in ("operator", "job") else "inbound_peer"
    )
    # Read from the row rather than taken as a second argument: `delivered` says which query
    # produced this entry, and abandonment is a property of the entry itself. Two callers pass
    # `delivered=False` and only rows carrying a reason are abandoned, so there is nothing for a
    # caller to get wrong.
    abandoned = not delivered and entry.abandoned_reason is not None
    return TimelineEntry(
        id=entry.id,
        kind=kind,
        content=entry.content,
        # `arrived_at`, not `withdrawn_at`, for an abandoned entry: it keeps the place in the
        # thread where the operator last saw it waiting, which is where they will look for it.
        timestamp=entry.delivered_at if delivered and entry.delivered_at else entry.arrived_at,
        delivery_state=("delivered" if delivered else "abandoned" if abandoned else "queued"),
        participant=entry.origin_agent,
        run_id=entry.delivered_in_run_id,
        sequence=entry.sequence,
        hop_depth=entry.hop_depth,
        # `None` when abandoned, for the same reason it is `None` when delivered: this flag is
        # what draws the Continue control, and `release_entry` refuses a row that is no longer
        # `queued`. Offering it would be an offer to be told no.
        hop_budget_exceeded=(
            None if delivered or abandoned or hop_budget is None else entry.hop_depth > hop_budget
        ),
        abandoned_reason=entry.abandoned_reason if abandoned else None,
    )


def _output_to_timeline(output: AgentOutput) -> TimelineEntry:
    return TimelineEntry(
        id=output.id,
        kind="agent_output",
        content=output.content,
        timestamp=output.timestamp,
        output_kind=output.kind,
        payload=output.payload,
        run_id=output.run_id,
        sequence=output.sequence,
    )


def _message_to_timeline(msg: Message) -> TimelineEntry:
    return TimelineEntry(
        id=msg.id,
        kind="outbound_peer",
        content=msg.content,
        timestamp=msg.timestamp,
        participant=msg.recipient,
        subject=msg.subject,
    )


def _proposal_to_timeline(proposal: SettingsProposal) -> TimelineEntry:
    return TimelineEntry(
        id=proposal.id,
        kind="settings_proposal",
        content=proposal.summary or "",
        timestamp=proposal.created_at,
        run_id=proposal.run_id,
        proposal_id=proposal.id,
    )


async def _hop_budget(session: AsyncSession, project_id: str) -> Optional[int]:
    project_row = await session.get(Project, project_id)
    return project_row.hop_budget if project_row else None


async def _queued_entries_for(
    session: AsyncSession,
    project_id: str,
    agent: str,
    hop_budget: Optional[int],
    conversation_id: Optional[str] = None,
) -> List[TimelineEntry]:
    """Every entry still waiting for delivery, plus every entry the Hub gave up on.

    The waiting ones belong to whichever turn drains them next, so they cannot be scoped to a
    past session. The abandoned ones belong to nothing — that is the point of showing them
    (F87): `state == "queued"` alone removed a message the Hub dropped from the only place the
    operator would look for it, and `waiting_count` returned to zero at the same moment, so a
    dropped input and a delivered one left the conversation looking identical.

    Keyed on `abandoned_reason` rather than on `state == "withdrawn"`, because an operator
    withdrawal reaches that same state. Putting one of those back would re-show a message they
    chose to take away.
    """
    predicates = [
        InboundQueueEntry.project_id == project_id,
        InboundQueueEntry.agent == agent,
        or_(
            InboundQueueEntry.state == "queued",
            and_(
                InboundQueueEntry.state == "withdrawn",
                InboundQueueEntry.abandoned_reason.is_not(None),
            ),
        ),
    ]
    if conversation_id is not None:
        predicates.append(InboundQueueEntry.conversation_id == conversation_id)
    result = await session.execute(
        select(InboundQueueEntry).where(*predicates).order_by(InboundQueueEntry.sequence)
    )
    return [
        _queue_entry_to_timeline(entry, hop_budget, delivered=False)
        for entry in result.scalars().all()
    ]


def _split_undelivered(
    entries: List[TimelineEntry],
) -> Tuple[List[TimelineEntry], List[TimelineEntry]]:
    """(still waiting, abandoned), from `_queued_entries_for`'s answer (F275).

    A waiting entry belongs to whichever turn drains it next, so it is appended after the sorted
    history. An abandoned one is finished and happened when it arrived — before the failed runs
    that gave up on it — so it is sorted in by its own timestamp (`arrived_at`). Appending it put
    the operator's message after the three failures it caused.
    """
    waiting = [entry for entry in entries if entry.delivery_state != "abandoned"]
    abandoned = [entry for entry in entries if entry.delivery_state == "abandoned"]
    return waiting, abandoned


async def _run_facts_for(
    session: AsyncSession,
    project_id: str,
    entries: List[TimelineEntry],
) -> Dict[str, RunFacts]:
    """How every run these entries name actually went, keyed by run id.

    Bounded by the id set the caller is about to return, not by a window and not by a
    conversation (design D2). `Run` does carry `conversation_id`, but querying on it would rely
    on `Run.conversation_id` and `AgentOutput.conversation_id` agreeing — a denormalization
    holding — rather than on the ids the response is literally returning, and the recent-chat
    route is cross-conversation and would need this form anyway. No `ORDER BY` and no `LIMIT`:
    the id set is the bound, and dropping any of it would leave a turn on screen with no
    outcome, which is the whole defect.

    Pass the **final** entries list. A map built before a truncation or before the still-queued
    entries are appended describes a different list than the one the route returns.

    The `project_id` predicate is enforcement, not inference: the ids come from rows this route
    already filtered, so the query would be safe without it — but the map is a new cross-project
    leak surface, `test_bola.py` covers these routes because that matters, and
    `ix_runs_project_agent_moments` makes the predicate free.
    """
    run_ids = {entry.run_id for entry in entries if entry.run_id}
    if not run_ids:
        return {}

    run_res = await session.execute(
        select(Run).where(Run.project_id == project_id, Run.id.in_(run_ids))
    )
    return {
        run.id: RunFacts(
            # D5: one rename at the boundary; every other value is the row's own.
            status="started" if run.status == "running" else run.status,
            exit_code=run.exit_code,
            started_at=run.started_at,
            ended_at=run.ended_at,
            # The row's own value, passed through without a default: `None` means this run was
            # never observed and `[]` means it was observed and nothing left its workspace, and
            # coalescing the first into the second would be the one mistake this column exists
            # to prevent.
            outside_workspace_writes=run.outside_workspace_writes,
            harness_mcp_status=run.harness_mcp_status,
            plane_surface=run.plane_surface,
            runner_id=run.runner_id,
            model=run.model,
            effort=run.effort,
            error=fit_run_error(run.error),
        )
        for run in run_res.scalars()
    }


async def _loops_by_conversation(
    session: AsyncSession, conversation_ids: List[str]
) -> Dict[str, ConversationLoop]:
    """Which loop, if any, fired each of these conversations — one query for the whole page.

    Batched rather than per row, following `_batch_loop_summaries`: the conversation list is the
    navigation rail, so a per-row query would be one round trip per thread on every render.

    The join to `Loop` is inner on purpose. `JobRun.conversation_id -> AIJob -> Loop` yields a row
    only where a loop actually exists, so a plain scheduled job — same `origin == "job"`, no
    `Loop` — falls out with nothing and its conversation gets no marker. That distinction is the
    whole reason this cannot be derived from `origin`.
    """
    if not conversation_ids:
        return {}
    result = await session.execute(
        select(JobRun.conversation_id, Loop.id, AIJob.name, JobRun.fired_at)
        .join(AIJob, AIJob.id == JobRun.job_id)
        .join(Loop, Loop.job_id == AIJob.id)
        .where(JobRun.conversation_id.in_(conversation_ids))
        # A resume-mode job fires repeatedly onto one conversation, and two jobs can in principle
        # reach the same thread. Newest firing first, then first-write-wins below, so the marker
        # is deterministic rather than whatever the database happened to return first.
        .order_by(JobRun.fired_at.desc())
    )
    loops: Dict[str, ConversationLoop] = {}
    for conversation_id, loop_id, job_name, _fired_at in result.all():
        if conversation_id not in loops:
            loops[conversation_id] = ConversationLoop(id=loop_id, label=job_name)
    return loops


async def _to_response(
    session: AsyncSession,
    conversations: List[Conversation],
    operator_threads: Optional[Set[str]] = None,
) -> List[ConversationResponse]:
    """Serialise conversations with their attention state, one query for the whole page.

    `operator_threads` is the project's set, when the caller has already read it."""
    await backfill_titles(session, conversations)
    conversation_ids = [row.id for row in conversations]
    if operator_threads is None:
        operator_threads = (
            await operator_thread_ids(session, conversations[0].project_id)
            if conversations
            else set()
        )
    activity = await last_activity(session, conversations)
    attention = await conversation_attention(session, conversation_ids)
    loops = await _loops_by_conversation(session, conversation_ids)
    context = (
        await context_reading_by_conversation(
            session, conversations[0].project_id, conversation_ids
        )
        if conversations
        else {}
    )
    runners = await _runners_by_agent(session, conversations)
    started = await _started_clis(session, conversation_ids)
    billing = await claude_billing_by_conversation(session, conversation_ids)
    responses = []
    for row in conversations:
        response = ConversationResponse.model_validate(row, from_attributes=True)
        response.model_unrecognised = _model_unrecognised(row, runners.get(row.agent))
        response.attention = attention.get(row.id, "idle")  # type: ignore[assignment]
        response.loop = loops.get(row.id)
        response.context_usage = context.get(row.id)
        response.started_cli = started.get(row.id)
        response.claude_billing = billing.get(row.id)
        response.operator_thread = row.id in operator_threads
        response.last_activity_at = activity.get(row.id)
        responses.append(response)
    return responses


async def _started_clis(session: AsyncSession, conversation_ids: List[str]) -> Dict[str, str]:
    """The CLI each conversation's latest run with a recorded runner launched on, in one query."""
    if not conversation_ids:
        return {}
    rows = await session.execute(
        select(Run.conversation_id, Runner.cli)
        .join(Runner, Runner.id == Run.runner_id)
        .where(Run.conversation_id.in_(conversation_ids))
        .order_by(Run.started_at.desc())
    )
    started: Dict[str, str] = {}
    for conversation_id, cli in rows.all():
        started.setdefault(conversation_id, cli)
    return started


async def _runners_by_agent(
    session: AsyncSession, conversations: List[Conversation]
) -> Dict[str, Runner]:
    """Each agent's bound runner, for the conversations whose stored overrides name a model."""
    agents = {row.agent for row in conversations if (row.runtime_overrides or {}).get("model")}
    if not agents:
        return {}
    rows = await session.execute(
        select(Agent.name, Runner)
        .join(Runner, Runner.id == Agent.runner_id)
        .where(Agent.project_id == conversations[0].project_id, Agent.name.in_(agents))
    )
    return dict(rows.tuples().all())


def _model_unrecognised(conversation: Conversation, runner: Optional[Runner]) -> bool:
    model = (conversation.runtime_overrides or {}).get("model")
    if not model or runner is None or has_provider(runner.provider_config):
        return False
    return not model_is_declared(runner.cli, model)


async def _owned_conversation(
    session: AsyncSession, project_id: str, agent: str, conversation_id: str
) -> Conversation:
    """Fetch a conversation, or 404 if it is not this project's and this agent's.

    404 rather than 403 for a conversation belonging to another project: whether an id exists
    elsewhere is not this caller's to learn.
    """
    conversation = await get_conversation_by_id(session, conversation_id)
    if conversation is None or conversation.project_id != project_id or conversation.agent != agent:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conversation


async def _broadcast_conversation(project_id: str, conversation: Conversation) -> None:
    await sse_manager.broadcast(
        project_id,
        "conversation_updated",
        {
            "project_id": project_id,
            "agent": conversation.agent,
            "conversation_id": conversation.id,
            "lifecycle": conversation.lifecycle,
            "title": conversation.title,
        },
    )


@router.get("/{agent}/conversations", response_model=List[ConversationResponse])
async def list_conversations(
    agent: str,
    lifecycle: Literal["open", "archived", "all"] = Query("open"),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """List the durable conversations owned by one project agent.

    Archived conversations are excluded by default; `?lifecycle=archived` returns exactly those,
    so a surface offering "Show archived" gets both the rows and their count from one request.
    """
    project_id, _ = project
    # F194: without this a typo'd name answered `[]`, the same as an agent with nothing to show.
    await require_known_agent(session, project_id, agent)
    predicates = [Conversation.project_id == project_id, Conversation.agent == agent]
    if lifecycle != "all":
        predicates.append(Conversation.lifecycle == lifecycle)
    result = await session.execute(
        select(Conversation)
        .where(*predicates)
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
    )
    return await _to_response(session, list(result.scalars()))


@conversations_router.get("", response_model=ProjectConversationsResponse)
async def list_project_conversations(
    lifecycle: Literal["open", "archived", "all"] = Query("open"),
    operator_threads: bool = Query(False),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Every conversation in the project, across its agents, most recent activity first.

    What navigation reads: the tree groups these by agent, the recency view lists them as they
    come. One request either way, so switching views costs nothing and expanding an agent shows
    its conversations immediately rather than starting a fetch.

    `operator_threads=true` narrows it to the operator's threads, newest `last_activity_at` first,
    and the archived counts to theirs (profiles-threads-and-builds-everywhere D1). The client
    raises the threads waiting on the operator above the rest.
    """
    project_id, _ = project
    return await _project_conversations(session, project_id, lifecycle, operator_threads)


class AttachedSpecDocument(BaseModel):
    path: str
    title: str
    phase: str
    step: Optional[str] = None


class ConversationSpecDocumentsResponse(BaseModel):
    """The conversation's own document (FR-11), and the documents offered to it.

    `offers` are the change documents an agent of this conversation created that the operator has
    not answered here (FR-7)."""

    attached: Optional[AttachedSpecDocument] = None
    offers: List[Dict[str, Any]] = Field(default_factory=list)


class ConversationSpecDocumentRequest(RequestModel):
    #: The document to make this conversation's own, or null to clear it (Stop exploring).
    path: Optional[str] = Field(default=None, max_length=512)


class ConversationSpecDocumentResponse(BaseModel):
    attached: Optional[AttachedSpecDocument] = None


async def _project_conversation(
    session: AsyncSession, project_id: str, conversation_id: str
) -> Conversation:
    conversation = await get_conversation_by_id(session, conversation_id)
    if conversation is None or conversation.project_id != project_id:
        raise HTTPException(
            status_code=404,
            detail={
                "message": f"No conversation {conversation_id} in this project",
                "code": "unknown_conversation",
            },
        )
    return conversation


@conversations_router.get(
    "/{conversation_id}/spec-documents", response_model=ConversationSpecDocumentsResponse
)
async def get_conversation_spec_documents(
    conversation_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """The document this conversation has open, which is its own (FR-11, FR-12, design D3).

    Read when the conversation is opened, from wherever and after a reload, so it shows its own
    document and never the one the operator was looking at before. An archived or deleted
    document reads as `attached: null`.
    """
    project_id, _ = project
    conversation = await _project_conversation(session, project_id, conversation_id)
    return ConversationSpecDocumentsResponse(
        attached=await conversation_document.attached(session, conversation),
        offers=await conversation_document.offers(session, conversation),
    )


class SpecDocumentAnswerRequest(RequestModel):
    path: str = Field(max_length=512)
    answer: Literal["open", "not_now"]


@conversations_router.post(
    "/{conversation_id}/spec-documents/answer", response_model=ConversationSpecDocumentsResponse
)
async def answer_conversation_spec_document_offer(
    conversation_id: str,
    body: SpecDocumentAnswerRequest,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Answer the notice for a document an agent created here (FR-8, FR-9).

    `open` makes it this conversation's document; `not_now` hides the notice for that document in
    this conversation and changes nothing else. Either way the answer is recorded, so it holds
    after a reload.
    """
    project_id, _ = project
    conversation = await _project_conversation(session, project_id, conversation_id)
    try:
        await conversation_document.answer_offer(session, conversation, body.path, body.answer)
    except LookupError:
        raise HTTPException(
            status_code=404,
            detail={
                "message": f"No document {body.path} in this project",
                "code": "unknown_document",
            },
        ) from None
    await session.commit()
    await session.refresh(conversation)
    attached = await conversation_document.attached(session, conversation)
    if body.answer == "open":
        await sse_manager.broadcast(
            project_id,
            "conversation_updated",
            {
                "project_id": project_id,
                "agent": conversation.agent,
                "conversation_id": conversation.id,
                "lifecycle": conversation.lifecycle,
                "title": conversation.title,
                "spec_document": attached["path"] if attached else None,
            },
        )
    return ConversationSpecDocumentsResponse(
        attached=attached, offers=await conversation_document.offers(session, conversation)
    )


@conversations_router.put(
    "/{conversation_id}/spec-document", response_model=ConversationSpecDocumentResponse
)
async def put_conversation_spec_document(
    conversation_id: str,
    body: ConversationSpecDocumentRequest,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Open a document in this conversation, or clear it with `path: null` (Stop exploring).

    Recorded without a message being sent, so an opened document survives a reload. Clearing
    changes nothing about the document itself.
    """
    project_id, _ = project
    conversation = await _project_conversation(session, project_id, conversation_id)
    try:
        await conversation_document.set_by_path(session, conversation, body.path)
    except LookupError:
        raise HTTPException(
            status_code=404,
            detail={
                "message": f"No document {body.path} in this project",
                "code": "unknown_document",
            },
        ) from None
    await session.commit()
    await session.refresh(conversation)
    attached = await conversation_document.attached(session, conversation)
    await sse_manager.broadcast(
        project_id,
        "conversation_updated",
        {
            "project_id": project_id,
            "agent": conversation.agent,
            "conversation_id": conversation.id,
            "lifecycle": conversation.lifecycle,
            "title": conversation.title,
            "spec_document": attached["path"] if attached else None,
        },
    )
    return ConversationSpecDocumentResponse(attached=attached)


#: How many projects one sidebar listing request may name; more than any rail shows.
SIDEBAR_LISTING_LIMIT = 200


class SidebarConversationsResponse(BaseModel):
    """Each named project's listing, exactly as its own `GET .../conversations` would answer it.

    `missing` names the requested projects this Hub does not have, which the per-project route
    would have answered 404."""

    projects: Dict[str, ProjectConversationsResponse]
    missing: List[str] = []


@instance_conversations_router.get("", response_model=SidebarConversationsResponse)
async def list_sidebar_conversations(
    project_id: List[str] = Query(..., min_length=1, max_length=SIDEBAR_LISTING_LIMIT),
    lifecycle: Literal["open", "archived", "all"] = Query("open"),
    operator_threads: bool = Query(False),
    operator: OperatorCredential = Depends(get_operator),
    session: AsyncSession = Depends(get_session),
):
    """Several projects' conversation listings in one request: what the rail reads on first open.

    The rail draws every registered project, so one request per project made the first open of
    the app scale with the sidebar (25 projects, 25 requests queued behind each other). Each body
    is built by the same function as the per-project route, so the two cannot disagree.
    """
    del operator
    wanted = list(dict.fromkeys(project_id))
    known = set((await session.execute(select(Project.id).where(Project.id.in_(wanted)))).scalars())
    projects = {}
    for pid in wanted:
        if pid in known:
            projects[pid] = await _project_conversations(session, pid, lifecycle, operator_threads)
    return SidebarConversationsResponse(
        projects=projects, missing=[pid for pid in wanted if pid not in known]
    )


async def _project_conversations(
    session: AsyncSession, project_id: str, lifecycle: str, operator_threads: bool = False
) -> ProjectConversationsResponse:
    threads = await operator_thread_ids(session, project_id)
    predicates = [Conversation.project_id == project_id]
    if lifecycle != "all":
        predicates.append(Conversation.lifecycle == lifecycle)
    archived_predicates = [
        Conversation.project_id == project_id,
        Conversation.lifecycle == "archived",
    ]
    if operator_threads:
        predicates.append(Conversation.id.in_(threads))
        archived_predicates.append(Conversation.id.in_(threads))
    result = await session.execute(
        select(Conversation)
        .where(*predicates)
        .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
    )
    archived = await session.execute(
        select(Conversation.agent, func.count())
        .where(*archived_predicates)
        .group_by(Conversation.agent)
    )
    archived_by_agent = dict(archived.all())
    conversations = await _to_response(session, list(result.scalars()), threads)
    if operator_threads:
        # Stable, so rows tied on activity keep the newest-updated-first order of the query.
        conversations.sort(key=lambda row: row.last_activity_at or row.updated_at, reverse=True)
    return ProjectConversationsResponse(
        conversations=conversations,
        archived_count=sum(archived_by_agent.values()),
        archived_by_agent=archived_by_agent,
    )


@router.patch("/{agent}/conversations/{conversation_id}", response_model=ConversationResponse)
async def rename_conversation(
    agent: str,
    conversation_id: str,
    body: ConversationRenameRequest,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Set a conversation's title, and record that the operator set it.

    Recording who set it is what makes an operator's title survive title generation.
    """
    project_id, _ = project
    conversation = await _owned_conversation(session, project_id, agent, conversation_id)

    title = " ".join(body.title.split())
    if not title:
        raise HTTPException(status_code=400, detail="A title cannot be empty")
    if len(title) > CONVERSATION_TITLE_MAX_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"A title cannot exceed {CONVERSATION_TITLE_MAX_LENGTH} characters",
        )

    conversation.title = title
    conversation.title_set_by_operator = True
    await session.commit()
    await session.refresh(conversation)
    await _broadcast_conversation(project_id, conversation)
    return (await _to_response(session, [conversation]))[0]


@router.delete("/{agent}/conversations/{conversation_id}/task", response_model=ConversationResponse)
async def release_conversation_task(
    agent: str,
    conversation_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Stop attributing this thread's turns to the task it was bound to.

    The operator's half of design D7. The other half is automatic — approving or rejecting the task
    releases every thread bound to it. Nothing else does: a binding is never dropped because the
    conversation *seems* to have moved on, since a wrong guess silently stops checking runs, and a
    mechanism that quietly stops enforcing is worse than one that never started.

    Idempotent. Releasing an unbound thread is not an error; it is the state the caller asked for.
    """
    project_id, _ = project
    conversation = await _owned_conversation(session, project_id, agent, conversation_id)

    conversation.task_id = None
    await session.commit()
    await session.refresh(conversation)
    await _broadcast_conversation(project_id, conversation)
    return (await _to_response(session, [conversation]))[0]


@router.post(
    "/{agent}/conversations/{conversation_id}/archive", response_model=ConversationResponse
)
async def archive_conversation(
    agent: str,
    conversation_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Archive a conversation, or refuse with the reason it cannot be archived yet."""
    project_id, _ = project
    conversation = await _owned_conversation(session, project_id, agent, conversation_id)

    obstruction = await archivable(session, conversation)
    if obstruction is not None:
        raise HTTPException(status_code=409, detail=obstruction)

    archive(conversation, by=ARCHIVED_BY_OPERATOR)
    await session.commit()
    await session.refresh(conversation)
    await _broadcast_conversation(project_id, conversation)
    return (await _to_response(session, [conversation]))[0]


@router.post(
    "/{agent}/conversations/{conversation_id}/unarchive", response_model=ConversationResponse
)
async def unarchive_conversation(
    agent: str,
    conversation_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Reopen an archived conversation, unless a Checkpoint handed its work to a successor.

    F816: reopening that predecessor made a second live line of work -- a working composer on the
    old session while the successor holds the same work -- so it is refused, naming the successor.
    Its history stays readable, archived.
    """
    project_id, _ = project
    conversation = await _owned_conversation(session, project_id, agent, conversation_id)

    prior = await handover_of(session, conversation_id)
    if prior is not None:
        handed_by, successor = prior
        raise HTTPException(
            status_code=409,
            detail=(
                f"Conversation {conversation_id} was cut over to {successor} (checkpoint "
                f"{handed_by}), which holds its work; continue there. This one stays archived "
                "and readable."
            ),
        )

    unarchive(conversation)
    await session.commit()
    await session.refresh(conversation)
    await _broadcast_conversation(project_id, conversation)
    # Input queued into it while archived waits with "Unarchive it to deliver this input" as its
    # reason, so reopening is what delivers it (F1047). A failure here is not the reopen's.
    from ...turn_scheduler import schedule_accepted

    await schedule_accepted(project_id, agent)
    return (await _to_response(session, [conversation]))[0]


@router.get("/{agent}/chat/{conversation_id}", response_model=ChatHistoryResponse)
async def get_chat_history(
    agent: str,
    conversation_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Full merged timeline for one durable conversation."""
    project_id, _ = project

    conversation = await get_conversation_by_id(session, conversation_id)
    if conversation is None or conversation.project_id != project_id or conversation.agent != agent:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Conversation not found")

    output_q = (
        select(AgentOutput)
        .where(
            AgentOutput.project_id == project_id,
            AgentOutput.agent == agent,
            AgentOutput.conversation_id == conversation_id,
        )
        .order_by(
            AgentOutput.timestamp.asc(),
            func.coalesce(AgentOutput.sequence, -1).asc(),
            AgentOutput.id.asc(),
        )
    )
    # Delivered operator input AND inbound peer traffic — a delivered entry's run
    # gives exact session attribution.
    delivered_q = (
        select(InboundQueueEntry)
        .where(
            InboundQueueEntry.project_id == project_id,
            InboundQueueEntry.agent == agent,
            InboundQueueEntry.conversation_id == conversation_id,
            InboundQueueEntry.state == "delivered",
        )
        .order_by(InboundQueueEntry.sequence)
    )
    outbound_q = (
        select(Message)
        .where(
            Message.project_id == project_id,
            Message.sender == agent,
            Message.conversation_id == conversation_id,
        )
        .order_by(Message.timestamp.asc())
    )

    # A settings proposal an agent made in this conversation sits among its messages (D5).
    proposal_q = (
        select(SettingsProposal)
        .where(
            SettingsProposal.project_id == project_id,
            SettingsProposal.conversation_id == conversation_id,
        )
        .order_by(SettingsProposal.created_at.asc())
    )

    hop_budget, output_res, delivered_res, outbound_res, proposal_res = await asyncio.gather(
        _hop_budget(session, project_id),
        session.execute(output_q),
        session.execute(delivered_q),
        session.execute(outbound_q),
        session.execute(proposal_q),
    )

    entries: List[TimelineEntry] = []
    entries.extend(_output_to_timeline(o) for o in output_res.scalars().all())
    entries.extend(
        _queue_entry_to_timeline(entry, hop_budget, delivered=True)
        for entry in delivered_res.scalars().all()
    )
    entries.extend(_message_to_timeline(m) for m in outbound_res.scalars().all())
    entries.extend(_proposal_to_timeline(p) for p in proposal_res.scalars().all())
    waiting, abandoned = _split_undelivered(
        await _queued_entries_for(session, project_id, agent, hop_budget, conversation_id)
    )
    entries.extend(abandoned)
    entries.sort(key=lambda e: e.timestamp)
    entries.extend(waiting)

    return ChatHistoryResponse(
        conversation_id=conversation_id,
        session_id=conversation.provider_session_id,
        agent=agent,
        entries=entries,
        # After the sort and after the queued entries are appended, so the map covers every run
        # the returned list names — including one named by a still-queued or abandoned entry.
        runs=await _run_facts_for(session, project_id, entries),
    )


@router.get("/{agent}/chat", response_model=ChatHistoryResponse)
async def get_recent_chat(
    agent: str,
    limit: int = Query(50, ge=1, le=500),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Recent merged timeline across all sessions, plus this agent's current queue."""
    project_id, _ = project
    await require_known_agent(session, project_id, agent)  # F194

    output_q = (
        select(AgentOutput)
        .where(AgentOutput.project_id == project_id, AgentOutput.agent == agent)
        .order_by(
            AgentOutput.timestamp.desc(),
            func.coalesce(AgentOutput.sequence, -1).desc(),
            AgentOutput.id.desc(),
        )
        .limit(limit)
    )
    delivered_q = (
        select(InboundQueueEntry)
        .where(
            InboundQueueEntry.project_id == project_id,
            InboundQueueEntry.agent == agent,
            InboundQueueEntry.state == "delivered",
        )
        .order_by(InboundQueueEntry.sequence.desc())
        .limit(limit)
    )
    outbound_q = (
        select(Message)
        .where(Message.project_id == project_id, Message.sender == agent)
        .order_by(Message.timestamp.desc())
        .limit(limit)
    )

    hop_budget, output_res, delivered_res, outbound_res = await asyncio.gather(
        _hop_budget(session, project_id),
        session.execute(output_q),
        session.execute(delivered_q),
        session.execute(outbound_q),
    )

    entries: List[TimelineEntry] = []
    entries.extend(_output_to_timeline(o) for o in output_res.scalars().all())
    entries.extend(
        _queue_entry_to_timeline(entry, hop_budget, delivered=True)
        for entry in delivered_res.scalars().all()
    )
    entries.extend(_message_to_timeline(m) for m in outbound_res.scalars().all())
    waiting, abandoned = _split_undelivered(
        await _queued_entries_for(session, project_id, agent, hop_budget)
    )
    entries.extend(abandoned)
    entries.sort(key=lambda e: e.timestamp)
    entries = entries[-limit:]
    entries.extend(waiting)

    return ChatHistoryResponse(
        conversation_id=None,
        session_id=None,
        agent=agent,
        entries=entries,
        # After `entries[-limit:]` above, so the map describes what this response returns rather
        # than what it read: the truncated-away entries' runs are not this response's business
        # (design D3).
        runs=await _run_facts_for(session, project_id, entries),
    )
