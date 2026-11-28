"""Message endpoints — POST/GET/PATCH."""

from datetime import datetime, timezone
from typing import List, Literal, NamedTuple, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ... import agent_profiles, project_workspace
from ...auth import get_project
from ...conversations import (
    get_conversation_by_id,
    inherit_runtime_overrides,
    name_conversation,
    new_conversation,
    peer_bound_conversation,
    reachable_for_delivery,
    reopen_for_delivery,
    reply_bound_conversation,
)
from ...db.engine import get_session
from ...db.models import Agent, Message, Run
from ...inbound_queue import new_entry, project_limits
from ...run_task_binding import resolve_task_for_project
from ...schemas.common import SuccessResponse
from ...schemas.messages import OPERATOR_SENDER, MessageCreate, MessageResponse
from ...sse import sse_manager
from ...usage_accounting import project_budget_state
from ...utils import persist_accepted_event, persist_event, short_id
from ...worktrees import is_reserved_agent_name

router = APIRouter(prefix="/messages", tags=["messages"])


def held_note(msg_id: str, recipient: str, depth: int, budget: int) -> str:
    """What the sender of a message held by the hop budget is told, in one place (F361).

    Built here so the send routes and the `send_message` tool cannot word it differently. It is the
    moment the sender reads; nothing later tells them what became of the message.
    """
    return (
        f"Recorded as {msg_id}, but not delivered: this chain of messages has reached the "
        f"project's hop budget ({depth} of {budget}). {recipient} receives it only if the operator "
        "continues the chain or raises the budget. Sending it again queues it at the same depth. "
        "Do not tell anyone it was delivered; if it matters now, ask the operator with ask_user."
    )


def no_runner_note(msg_id: str, recipient: str) -> str:
    """What the sender of a message to an agent with no runner is told (F623)."""
    return (
        f"Recorded as {msg_id}, but not delivered: {recipient} has no runner, so nothing can run "
        f"it. {recipient} receives it when the operator binds one. Do not tell anyone it was "
        "delivered; if it matters now, ask the operator with ask_user."
    )


def token_budget_note(msg_id: str, recipient: str) -> str:
    """What the sender of a message queued behind a spent token budget is told (F815)."""
    return (
        f"Recorded as {msg_id}, but not delivered yet: the project's token budget is spent, so "
        f"{recipient}'s turn waits until the operator raises it. Do not tell anyone it was "
        "delivered; if it matters now, ask the operator with ask_user."
    )


class Held(NamedTuple):
    """Why a recorded message is not on its way: `hop_budget`, `no_runner` or `token_budget`."""

    reason: str
    note: str


def message_response(msg: Message, held: Optional[Held]) -> MessageResponse:
    """The send answer: the message, and what is holding it (`None` = nothing)."""
    response = MessageResponse.model_validate(msg)
    if held is not None:
        response.held = held.reason
        response.held_by_hop_budget = held.reason == "hop_budget"
        response.delivery_note = held.note
    return response


async def create_message_for_actor(
    body: MessageCreate,
    *,
    project_id: str,
    sender: str,
    run_id: Optional[str],
    session: AsyncSession,
) -> Tuple[Message, Optional[Held]]:
    if body.task_id:
        # Validated here, at the moment of the call, rather than at spawn. A task the sender cannot
        # see is a mistake worth learning about in the tool result they are already reading — not
        # through a run that quietly starts unbound and is never checked at its boundary.
        # What is stored is the stored id, however the sender named the task.
        body.task_id = (await resolve_task_for_project(session, body.task_id, project_id)).id
    msg = Message(
        id=f"msg-{short_id()}",
        project_id=project_id,
        sender=sender,
        recipient=body.recipient,
        subject=body.subject,
        content=body.content,
        type=body.type,
        timestamp=datetime.now(timezone.utc),
        task_id=body.task_id,
        created_by_run_id=run_id,
    )
    hop_budget, _ = await project_limits(session, project_id)
    # No run means the operator: the route refuses any other sender without one. An operator's
    # message starts a chain rather than continuing one, so it is depth zero, as the chat and
    # answer routes already queue it (F258, F395). It used to default to `hop_budget + 1`, a guard
    # from when agents also posted here without a run, which held every operator send as spent.
    by_operator = run_id is None
    # Timeline attribution: the operator has no agent timeline for this to land on.
    event_agent = None if by_operator else sender
    hop_depth = 0
    source_conversation_id = None
    if run_id:
        source_run = await session.get(Run, run_id)
        if (
            source_run is None
            or source_run.project_id != project_id
            or source_run.agent != sender
            or source_run.status != "running"
            or source_run.turn_depth is None
        ):
            raise HTTPException(status_code=409, detail="Message run identity is invalid or stale")
        hop_depth = source_run.turn_depth + 1
        # Recorded association, not inferred: the sender's timeline places this
        # outbound entry by the run it was actually sent from (task 8.3).
        msg.session_id = source_run.session_id
        msg.conversation_id = source_run.conversation_id
        source_conversation_id = source_run.conversation_id

    if not by_operator and is_reserved_agent_name(body.recipient):
        # The operator is never an agent row, so the lookup below always misses for these names —
        # but that 404 reads like a typo. Say what actually works instead (F77): the operator's own
        # sends (by_operator) keep today's answer, since this sentence is addressed to an agent.
        await persist_event(
            session,
            project_id,
            "agent_action_rejected",
            {
                "endpoint": "POST /messages",
                "reason": "operator_not_a_recipient",
                "recipient": body.recipient,
            },
            agent=event_agent,
            severity="warn",
        )
        raise HTTPException(
            status_code=404,
            detail=(
                "The operator is not a message recipient. What you write in your reply is what "
                "they read in this conversation; record a result on a task with update_task's "
                "notes; if you need their answer before you can continue, call ask_user."
            ),
        )

    if (
        not by_operator
        and body.recipient == sender
        and (not body.conversation_id or body.conversation_id == source_conversation_id)
    ):
        # F468: the operator is not a recipient, so a model asked to "message me" picks the nearest
        # name it has, its own, and the Hub queued it and started a second autonomous turn that
        # spent a model call acknowledging itself. Refused before any Message, queue entry or
        # trigger exists (operator's answer, 2026-09-30); the 400 names where the operator reads.
        # Narrowed to what F468 reproduced: an agent naming one of its OTHER conversations is the
        # deliberate capability of item 10 (2026-08-20), locked by
        # test_an_agent_can_message_its_own_other_conversation, and stays.
        await persist_event(
            session,
            project_id,
            "agent_action_rejected",
            {
                "endpoint": "POST /messages",
                "reason": "message_to_self",
                "recipient": body.recipient,
            },
            agent=event_agent,
            severity="warn",
        )
        raise HTTPException(
            status_code=400,
            detail=(
                f"You cannot send a message to yourself ('{body.recipient}'): it would only start "
                "another turn for you. To reach the operator, write it in your reply; record a "
                "result on a task with update_task's notes; if you need their answer before you "
                "can continue, call ask_user. To reach another agent, name that agent."
            ),
        )

    recipient_row = (
        (
            await session.execute(
                select(Agent).where(Agent.project_id == project_id, Agent.name == body.recipient)
            )
        )
        .scalars()
        .first()
    )
    recipient_exists = recipient_row.id if recipient_row is not None else None
    if recipient_exists is None:
        # Recorded on the SENDER's timeline — task 5.3: the Hub, not just the agent's own
        # tool-call error text, must make this visible to the operator. Without this,
        # send_message to a nonexistent recipient used to succeed silently (201, a real
        # message_id): the Message/InboundQueueEntry got created and queued, addressed to
        # a name no agent would ever poll.
        await persist_event(
            session,
            project_id,
            "agent_action_rejected",
            {
                "endpoint": "POST /messages",
                "reason": "unknown_recipient",
                "recipient": body.recipient,
            },
            agent=event_agent,
            severity="warn",
        )
        raise HTTPException(
            status_code=404,
            detail=(
                f"Unknown recipient '{body.recipient}': no agent by that name is "
                "registered in this project"
            ),
        )

    if recipient_row.folded_into:
        await persist_event(
            session,
            project_id,
            "agent_action_rejected",
            {
                "endpoint": "POST /messages",
                "reason": "agent_folded",
                "recipient": body.recipient,
            },
            agent=event_agent,
            severity="warn",
        )
        raise HTTPException(
            status_code=409,
            detail=agent_profiles.folded_detail(recipient_row.name, recipient_row.folded_into),
        )

    if recipient_row.lifecycle == "archived":
        # The archived-*agent* case, distinct from the archived-*conversation* case below: there
        # is no conversation to name, and opening a new one would not help — nothing runs an
        # archived agent, so the entry would sit queued forever. Same three-part contract, since
        # the reason it exists is the same one: the sender should not have to reconstruct its own
        # message from a context it has already moved past.
        await persist_event(
            session,
            project_id,
            "agent_action_rejected",
            {
                "endpoint": "POST /messages",
                "reason": "archived_agent",
                "recipient": body.recipient,
            },
            agent=event_agent,
            severity="warn",
        )
        raise HTTPException(
            status_code=409,
            detail=(
                f"Agent '{body.recipient}' is archived and cannot receive messages. Ask the "
                "operator to unarchive it, or send to a different agent. Your message was not "
                f"sent. Its content was:\n\n{body.content}"
            ),
        )

    if body.conversation_id and body.start_new_thread:
        # D4: naming a thread and asking for a new one are contradictory. Refuse rather than
        # silently preferring one, which would hide a caller's mistake. Same three-part shape as
        # the archived-conversation refusal below: cause, way out, message content back.
        await persist_event(
            session,
            project_id,
            "agent_action_rejected",
            {
                "endpoint": "POST /messages",
                "reason": "conflicting_conversation_directive",
                "recipient": body.recipient,
                "conversation_id": body.conversation_id,
            },
            agent=event_agent,
            severity="warn",
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot combine conversation_id with start_new_thread: naming a thread and "
                "asking for a new one are contradictory. Send again with only one of the two. "
                f"Your message was not sent. Its content was:\n\n{body.content}"
            ),
        )

    if body.conversation_id:
        recipient_conversation = await get_conversation_by_id(session, body.conversation_id)
        if (
            recipient_conversation is None
            or recipient_conversation.project_id != project_id
            or recipient_conversation.agent != body.recipient
        ):
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Unknown conversation '{body.conversation_id}': no conversation by that "
                    f"id belongs to '{body.recipient}' in this project"
                ),
            )
        if not reachable_for_delivery(recipient_conversation):
            # Three parts, and the third is the point: an agent whose send is refused should not
            # have to reconstruct its own message from a context it has already moved past.
            await persist_event(
                session,
                project_id,
                "agent_action_rejected",
                {
                    "endpoint": "POST /messages",
                    "reason": "archived_conversation",
                    "recipient": body.recipient,
                    "conversation_id": body.conversation_id,
                },
                agent=event_agent,
                severity="warn",
            )
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Conversation '{body.conversation_id}' is archived and cannot receive "
                    f"messages. Send to a new conversation with '{body.recipient}' instead, by "
                    "omitting conversation_id. Your message was not sent. Its content was:\n\n"
                    f"{body.content}"
                ),
            )
        # Named, and archived by the Hub as finished: reopened for this input (FR-15).
        await reopen_for_delivery(session, recipient_conversation, by="peer_message")
    elif body.start_new_thread:
        # D4: an explicit request for a fresh thread, bypassing both the forward and reverse
        # lookups on purpose. The newest binding wins subsequent forward lookups (task 4.4), so
        # this becomes the recipient's active thread with no extra state to track.
        recipient_conversation = new_conversation(
            project_id=project_id,
            agent=body.recipient,
            origin="operator" if by_operator else "peer",
        )
        recipient_conversation.bound_sender_conversation_id = source_conversation_id
        recipient_conversation.bound_sender_agent = None if source_conversation_id else sender
        session.add(recipient_conversation)
        await inherit_runtime_overrides(session, recipient_conversation)
    else:
        # The normal path — a sender does not know the recipient's thread ids, so omitting the
        # id is what agents actually do. It used to resolve to whatever thread the recipient
        # touched most recently: three `codex-1 → haiku-1` messages, one exchange by any human
        # reading, landed in three unrelated `haiku-1` threads. Delivery is bound instead, so the
        # same line of work reaches the same thread every time.
        recipient_conversation = await peer_bound_conversation(
            session,
            project_id=project_id,
            recipient=body.recipient,
            sender_conversation_id=source_conversation_id,
            sender=sender,
        )
        if recipient_conversation is None:
            # D1: reverse resolution — the sender's own thread may already point back at the
            # recipient, even though nothing points forward yet. Only reached on a forward miss,
            # so every delivery that resolved before this change still resolves identically.
            recipient_conversation = await reply_bound_conversation(
                session,
                project_id=project_id,
                recipient=body.recipient,
                sender_conversation_id=source_conversation_id,
            )
        if recipient_conversation is not None:
            # A thread the Hub archived as finished is reopened for this input (FR-15).
            await reopen_for_delivery(session, recipient_conversation, by="peer_message")
        if recipient_conversation is None:
            # Also the archive case, and deliberately not a refusal. A sender that *named* an
            # archived conversation is refused above, because it chose one; a binding whose
            # thread the operator archived is not the sender's doing, so it gets a successor
            # bound to the same sender rather than an error about a decision it did not make.
            recipient_conversation = new_conversation(
                project_id=project_id,
                agent=body.recipient,
                origin="operator" if by_operator else "peer",
            )
            recipient_conversation.bound_sender_conversation_id = source_conversation_id
            recipient_conversation.bound_sender_agent = None if source_conversation_id else sender
            session.add(recipient_conversation)
            # A peer message names no conversation, so this is where the operator's chosen
            # posture would otherwise be lost between one agent and the next.
            await inherit_runtime_overrides(session, recipient_conversation)

    entry = new_entry(
        project_id=project_id,
        agent=body.recipient,
        origin_type="operator" if by_operator else "agent",
        origin_agent=None if by_operator else sender,
        content=body.content,
        hop_depth=hop_depth,
        message_id=msg.id,
        conversation_id=recipient_conversation.id,
        # A named task is runtime state, not message decoration: carried on the entry so it
        # survives the queue and binds the run that eventually does the work. On the message alone
        # it went nowhere, which is why the board depended on agents remembering
        # (`2026-08-10-run-task-binding`, design D3).
        task_id=msg.task_id,
    )
    name_conversation(recipient_conversation, body.content)
    session.add_all([msg, entry])
    await session.commit()
    await session.refresh(msg)
    await sse_manager.broadcast(project_id, "message_created", _msg_dict(msg))
    # Post-commit events go on their own session and never raise: the message is accepted, and a
    # failed write here must not skip the start below (F349, design D3a).
    await persist_accepted_event(project_id, "message_created", _msg_dict(msg), agent=event_agent)
    queue_payload = {
        "entry_id": entry.id,
        "agent": entry.agent,
        "origin_type": entry.origin_type,
        "origin_agent": entry.origin_agent,
        "hop_depth": hop_depth,
        "conversation_id": recipient_conversation.id,
        "source_conversation_id": source_conversation_id,
    }
    await persist_accepted_event(
        project_id, "queue_entry_queued", queue_payload, agent=body.recipient
    )
    await sse_manager.broadcast(project_id, "queue_entry_queued", queue_payload)
    if hop_depth > hop_budget:
        suspended = {
            "entry_id": entry.id,
            "agent": entry.agent,
            "hop_depth": hop_depth,
            "hop_budget": hop_budget,
        }
        await persist_accepted_event(
            project_id,
            "queue_chain_suspended",
            suspended,
            agent=body.recipient,
            severity="warn",
        )
        await sse_manager.broadcast(project_id, "queue_chain_suspended", suspended)

    from ...turn_scheduler import schedule_accepted

    await schedule_accepted(project_id, body.recipient)
    if hop_depth > hop_budget:
        return msg, Held("hop_budget", held_note(msg.id, body.recipient, hop_depth, hop_budget))
    if recipient_row.runner_id is None:
        return msg, Held("no_runner", no_runner_note(msg.id, body.recipient))
    # An agent's message makes an autonomous turn, which a spent budget holds; the operator's own
    # still runs (F814), so it is never reported held.
    if not by_operator and (await project_budget_state(session, project_id))["exhausted"]:
        return msg, Held("token_budget", token_budget_note(msg.id, body.recipient))
    return msg, None


@router.post("", response_model=MessageResponse, status_code=status.HTTP_201_CREATED)
async def create_message(
    body: MessageCreate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    if body.run_id is None and body.sender != OPERATOR_SENDER:
        # Identity is never taken from a request body. Without a run to check it against, a
        # `from` naming an agent is the operator speaking as that agent, and a name no one
        # registered became a listed agent through the roster's activity fallback (F261).
        raise HTTPException(
            status_code=422,
            detail=(
                f"'from' is '{body.sender}', but a message sent here without a run_id is the "
                f"operator's: omit 'from' or send it as '{OPERATOR_SENDER}'. An agent sends "
                "through its own run, with the send_message tool."
            ),
        )
    try:
        await project_workspace.resolve_project_workspace(session, project_id)
    except project_workspace.ProjectWorkspaceError as exc:
        project_workspace.raise_workspace_http_error(exc)

    msg, held = await create_message_for_actor(
        body,
        project_id=project_id,
        sender=body.sender,
        run_id=body.run_id,
        session=session,
    )
    return message_response(msg, held)


@router.get("", response_model=List[MessageResponse])
async def list_messages(
    agent: Optional[str] = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    history: bool = Query(False),
    # Refused rather than read as ascending: `DESC` or `newest` used to answer the oldest page
    # with a 200, which reads as the newest (F263).
    sort: Literal["asc", "desc"] = Query("asc"),
    conversation: Optional[str] = Query(None),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    q = select(Message).where(Message.project_id == project_id)
    if not history:
        q = q.where(Message.read == False)  # noqa: E712
    if agent:
        q = q.where(Message.recipient == agent)
    if conversation:
        # Here a conversation is an agent pair, `a:b`. Anything else, a `conv-` thread id above
        # all, is refused: it used to be dropped, so the answer was the whole project's mail read
        # as that thread's (F262).
        a, sep, b = conversation.partition(":")
        if not (sep and a and b):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"conversation '{conversation}' is not an agent pair: this filter takes "
                    "'<agent>:<agent>', the two agents whose messages to each other to list. A "
                    "thread's messages are in that conversation's timeline."
                ),
            )
        q = q.where(
            or_(
                and_(Message.sender == a, Message.recipient == b),
                and_(Message.sender == b, Message.recipient == a),
            )
        )
    order_col = Message.timestamp.desc() if sort == "desc" else Message.timestamp.asc()
    # `timestamp` ties on a coarse wall clock; insertion order (the rowid of this String-keyed table)
    # breaks the tie in the direction asked for.
    row_order = literal_column("messages.rowid")
    row_col = row_order.desc() if sort == "desc" else row_order.asc()
    q = q.order_by(order_col, row_col).offset(offset).limit(limit)
    result = await session.execute(q)
    return result.scalars().all()


@router.patch("/{message_id}/read", response_model=SuccessResponse)
async def mark_read(
    message_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    msg = await session.get(Message, message_id)
    if msg is None or msg.project_id != project_id:
        raise HTTPException(status_code=404, detail="Message not found")
    msg.read = True
    msg.read_at = datetime.now(timezone.utc)
    await session.commit()
    await sse_manager.broadcast(project_id, "message_read", {"id": message_id})
    await persist_event(session, project_id, "message_read", {"id": message_id})
    return SuccessResponse(message="Message marked as read")


def _msg_dict(msg: Message) -> dict:
    return {
        "id": msg.id,
        "from": msg.sender,
        "to": msg.recipient,
        "subject": msg.subject,
        "content": msg.content,
        "type": msg.type,
        "timestamp": msg.timestamp.isoformat() if msg.timestamp else None,
        "task_id": msg.task_id,
        "read": msg.read,
    }
