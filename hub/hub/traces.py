"""Traces of everything the Hub and its agents do (`a-run-is-a-trace-you-can-export`, trace-1019).

A run is one OpenTelemetry-shaped trace, named with the GenAI semantic conventions: its root is an
`invoke_agent` span carrying the prompt; each model call is a `chat` span, each tool call an
`execute_tool` span; a permission decision the run reports is an `aw.judge` span under its tool's
span; permission and `ask_user` waits and deliveries of queued input are spans of their own; a
runner's `retrying` status and its errors are span events. A worker invocation (manager jobs,
titles, checkpoints, distillation, vault reports) is a trace of one `chat` span.

**One writer per fact (design D1).** This module is the only writer of `trace_spans`, and each
function here is called from the seam that already records the fact it traces, inside that seam's
transaction: `start_run` from the run's creation, `observe_output` from `record_agent_output`,
`record_judge` from `/permission-decisions`, `record_deliveries` from `deliver_entries_with_run`,
`finish_run` from `record_turn_usage` (every end of every run passes it), `record_worker` from
`worker.record_invocation`. Nothing here keeps a second account that could drift: the permission and
`ask_user` waits are read from their own rows when the run ends.

**What the Hub does around the runs (`everything-the-hub-does-is-in-a-trace`, D1).** A request
(`aw.request`, recorded by `trace_requests.RequestTraceMiddleware`) is not written in the
transaction of what it records: it is put on an in-memory queue and written in batches by one
lifespan writer (`run_span_writer`), so a request never waits for its span and a span that cannot
be written never reaches the request; it is counted as dropped instead. The span being recorded is
the current one (`current_span`, a contextvar, D2), for what later attaches to it.

Ids are OTLP's (32 hex for a trace, 16 for a span) and deterministic: a run's trace id comes from
its run id, a tool span's from the run and the call, a model call's from the run and its position.
So a judge decision reported before its tool call was recorded still lands under it, and a write
retried on a locked database rewrites the same row instead of adding a second.

**Content is redacted (D2).** Every string stored passes `redact`: the run's registered secret
values (`run_secrets.scrub`) and the named secret patterns (`redact_text_secrets`), the same two
passes `record_agent_output` applies to the timeline. What arrives from `record_agent_output` has
already had both; the prompt, a judge's reason, a queued message and a worker's prompt and answer
have them here.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import inspect
import json
import logging
import os
import secrets
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
)

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy import event as sa_event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from . import run_secrets
from . import spend as spend_module
from .db.models import (
    Conversation,
    InboundQueueEntry,
    PermissionRequest,
    Project,
    Question,
    Run,
    Task,
    TraceSettings,
    TraceSpan,
    TurnUsage,
)
from .runner_events import redact_secrets, redact_text_secrets
from .subprocess_windows import no_console_kwargs
from .version import __version__

logger = logging.getLogger(__name__)

#: `gen_ai.provider.name` for each runner CLI the Hub spawns.
#: OpenCode's model comes from whichever provider the runner names (`<provider>/<model>`), so the
#: harness is what is named, as for Copilot.
PROVIDERS = {
    "claude": "anthropic",
    "codex": "openai",
    "copilot": "github_copilot",
    "opencode": "opencode",
}

#: Attributes whose value is content (prompt, response, tool I/O, a message): what the in-app view
#: collapses, and what the export carries as a JSON string.
CONTENT_ATTRIBUTES = (
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "aw.queue.content",
    "aw.question.text",
    "aw.question.answer",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hex(text: str, size: int) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:size]


def trace_id_for_run(run_id: str) -> str:
    return _hex(f"trace:run:{run_id}", 32)


def trace_id_for_worker(invocation_id: str) -> str:
    return _hex(f"trace:worker:{invocation_id}", 32)


def _span_id(*parts: str) -> str:
    return _hex("span:" + "\x1f".join(parts), 16)


def root_span_id(run_id: str) -> str:
    return _span_id("root", run_id)


def tool_span_id(run_id: str, call_id: str) -> str:
    return _span_id("tool", run_id, call_id)


def chat_span_id(run_id: str, segment: int) -> str:
    return _span_id("chat", run_id, str(segment))


def redact(run_id: Optional[str], value: Any) -> Any:
    """*value* with the run's registered secrets and the named secret patterns replaced."""
    return redact_text_secrets(run_secrets.scrub(run_id, value))


def _text_message(role: str, text: Optional[str]) -> List[Dict[str, Any]]:
    return [{"role": role, "parts": [{"type": "text", "content": text or ""}]}]


# --- the run's trace -------------------------------------------------------------------------


@dataclass
class _Cursor:
    """Where a live run's trace is: which model call is open, and where the next one starts.

    In memory only, and rebuilt from the rows when missing (a Hub restart), so it decides nothing
    a row does not also say; the ids it yields are deterministic either way."""

    trace_started_at: datetime
    boundary: datetime
    segment: int = 0
    chat_open: bool = False
    #: The chat span already in the store (or this session), so a line appends to it without
    #: reading it back (D3 of `turn-starts-approvals-and-evidence-never-freeze-the-hub`).
    chat_stored: Optional[str] = None
    #: The root's model and provider, which every chat span of the run is labelled with: read once
    #: rather than loading the root (tens of kilobytes of attributes) for every model call.
    chat_labels: Optional[Tuple[Optional[str], Optional[str]]] = None
    #: Started by `start_run` in this process, so every span of the run is one this cursor made:
    #: a span id it has not made does not exist yet, and need not be looked for before it is made.
    fresh: bool = False
    spans_made: set = field(default_factory=set)


_cursors: Dict[str, _Cursor] = {}


def start_run(
    session: AsyncSession,
    run: Run,
    *,
    prompt: Optional[str],
    runner: Optional[str],
    model: Optional[str],
    task_id: Optional[str] = None,
    runner_name: Optional[str] = None,
    launch_source: Optional[str] = None,
    launch_role: Optional[str] = None,
    events: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Stage the root span of *run*'s trace in *session*, which commits it with the run.

    The root names what the run launched with (`a-profile-runs-each-task-on-a-runner-and-model-
    chosen-from-its-pool`, FR-12): the runner record (`aw.runner.id`, `aw.runner.name`), the model
    and the effort, and which pool entry that was (`aw.launch.source`, `aw.launch.role`). *events*
    are lines the start has to say, such as a chosen entry that left the pool (FR-8)."""
    if run.started_at is None:
        # Set here, not left to the column default, so the root and the run start together.
        run.started_at = _now()
    started = run.started_at
    attributes: Dict[str, Any] = {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": run.agent,
        "gen_ai.conversation.id": run.conversation_id,
        "gen_ai.provider.name": PROVIDERS.get(runner or "", runner),
        "gen_ai.request.model": model,
        "gen_ai.input.messages": redact(run.id, _text_message("user", prompt)),
        "aw.run.id": run.id,
        "aw.project.id": run.project_id,
        "aw.runner.cli": runner,
        "aw.runner.id": getattr(run, "runner_id", None),
        "aw.runner.name": runner_name,
        "aw.request.effort": getattr(run, "effort", None),
        "aw.launch.source": launch_source,
        "aw.launch.role": launch_role,
        "aw.run.initiator": run.initiator,
        "aw.task.id": task_id or run.task_id,
        "aw.run.retry_of": run.divergence_source_run_id,
        "aw.run.workspace": run.workspace_dir,
    }
    session.add(
        TraceSpan(
            span_id=root_span_id(run.id),
            trace_id=trace_id_for_run(run.id),
            parent_span_id=None,
            project_id=run.project_id,
            run_id=run.id,
            name=f"invoke_agent {run.agent}",
            operation="invoke_agent",
            status="unset",
            start_time=started,
            trace_started_at=started,
            attributes={k: v for k, v in attributes.items() if v is not None},
            events=[
                {
                    "name": event["name"],
                    "time": started.isoformat(),
                    "attributes": {
                        k: v for k, v in (event.get("attributes") or {}).items() if v is not None
                    },
                }
                for event in events or []
            ],
        )
    )
    _cursors[run.id] = _Cursor(trace_started_at=started, boundary=started, fresh=True)


def cursor_snapshot(run_ids: Iterable[str]) -> Dict[str, Optional[_Cursor]]:
    """Copies of *run_ids*' cursors, for a batch write to restore if its transaction rolls back
    (`output_recording.flush_streamed`): the cursor moves as each line is traced, and a line traced
    again after a rollback must start from where it did the first time."""
    return {
        run_id: (
            dataclasses.replace(_cursors[run_id], spans_made=set(_cursors[run_id].spans_made))
            if run_id in _cursors
            else None
        )
        for run_id in run_ids
    }


def cursor_restore(snapshot: Dict[str, Optional[_Cursor]]) -> None:
    for run_id, cursor in snapshot.items():
        if cursor is None:
            _cursors.pop(run_id, None)
        else:
            _cursors[run_id] = dataclasses.replace(cursor, spans_made=set(cursor.spans_made))


async def _cursor(db: AsyncSession, run_id: str) -> Optional[_Cursor]:
    cursor = _cursors.get(run_id)
    if cursor is not None:
        return cursor
    root = await db.get(TraceSpan, root_span_id(run_id))
    if root is None:
        return None  # a run that started before traces existed, or whose trace was cleared
    segments = (
        await db.execute(
            select(func.count())
            .select_from(TraceSpan)
            .where(TraceSpan.run_id == run_id, TraceSpan.operation == "chat")
        )
    ).scalar_one()
    # Whatever model call was open belonged to the process that is gone; the next one is new.
    last_end = (
        await db.execute(select(func.max(TraceSpan.end_time)).where(TraceSpan.run_id == run_id))
    ).scalar_one()
    if isinstance(last_end, str):  # an aggregate skips the column's type decorator
        last_end = datetime.fromisoformat(last_end)
    if last_end is not None and last_end.tzinfo is None:
        last_end = last_end.replace(tzinfo=timezone.utc)
    cursor = _Cursor(
        trace_started_at=root.trace_started_at,
        boundary=last_end or root.start_time,
        segment=segments,
        chat_open=False,
    )
    _cursors[run_id] = cursor
    return cursor


def _child(
    *,
    span_id: str,
    run_id: str,
    project_id: str,
    parent: str,
    name: str,
    operation: str,
    start: datetime,
    trace_started_at: datetime,
    attributes: Dict[str, Any],
) -> TraceSpan:
    return TraceSpan(
        span_id=span_id,
        trace_id=trace_id_for_run(run_id),
        parent_span_id=parent,
        project_id=project_id,
        run_id=run_id,
        name=name,
        operation=operation,
        status="unset",
        start_time=start,
        trace_started_at=trace_started_at,
        attributes={k: v for k, v in attributes.items() if v is not None},
        events=[],
    )


async def _chat_span(
    db: AsyncSession, project_id: str, run_id: str, cursor: _Cursor, at: datetime
) -> TraceSpan:
    if not cursor.chat_open:
        cursor.chat_open = True
    span_id = chat_span_id(run_id, cursor.segment)
    span = await _existing(db, cursor, span_id)
    if span is None:
        if cursor.chat_labels is None:
            root = await db.get(TraceSpan, root_span_id(run_id))
            cursor.chat_labels = (
                (root.attributes or {}).get("gen_ai.request.model") if root else None,
                (root.attributes or {}).get("gen_ai.provider.name") if root else None,
            )
        model, provider = cursor.chat_labels
        span = _child(
            span_id=span_id,
            run_id=run_id,
            project_id=project_id,
            parent=root_span_id(run_id),
            name=f"chat {model}" if model else "chat",
            operation="chat",
            start=min(cursor.boundary, at),
            trace_started_at=cursor.trace_started_at,
            attributes={
                "gen_ai.operation.name": "chat",
                "gen_ai.request.model": model,
                "gen_ai.provider.name": provider,
                "gen_ai.output.messages": [{"role": "assistant", "parts": []}],
            },
        )
        db.add(span)
        cursor.spans_made.add(span_id)
    return span


def _tool_result_attributes(data: Dict[str, Any]) -> Dict[str, Any]:
    added: Dict[str, Any] = {"gen_ai.tool.call.result": data.get("output")}
    if data.get("truncated"):
        added["aw.tool.result_truncated"] = True
    if data.get("status"):
        added["aw.tool.status"] = data.get("status")
    return added


def _tool_failed(data: Dict[str, Any]) -> bool:
    return bool(data.get("is_error") or data.get("status") == "interrupted")


def _held(db: AsyncSession, span_id: str) -> Optional[TraceSpan]:
    return db.sync_session.identity_map.get(db.sync_session.identity_key(TraceSpan, span_id))


async def _end_tool_span(
    db: AsyncSession,
    cursor: _Cursor,
    span_id: str,
    data: Dict[str, Any],
    content: str,
    at: datetime,
) -> bool:
    """Set a tool call's result on its stored span in one statement (`json_set`); False where the
    span is not known to be stored, or this session holds it, or the statement found no row."""
    if not cursor.fresh or span_id not in cursor.spans_made or _held(db, span_id) is not None:
        return False
    arguments: List[Any] = []
    for key, value in _tool_result_attributes(data).items():
        arguments += [f'$."{key}"', func.json(json.dumps(value, default=str, ensure_ascii=False))]
    failed = _tool_failed(data)
    values: Dict[str, Any] = {
        "attributes": func.json_set(TraceSpan.attributes, *arguments),
        "end_time": at,
        "ended": True,
        "status": "error" if failed else "ok",
    }
    if failed:
        values["status_message"] = content
    result = await db.execute(
        update(TraceSpan)
        .where(TraceSpan.span_id == span_id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)


async def _existing(db: AsyncSession, cursor: _Cursor, span_id: str) -> Optional[TraceSpan]:
    """The span, or None -- without a read where the run's own fresh cursor never made it."""
    if cursor.fresh and span_id not in cursor.spans_made:
        return None
    return await db.get(TraceSpan, span_id)


#: Where a chat span's parts are, as a JSON path into its attributes.
_PARTS_PATH = '$."gen_ai.output.messages"[#-1].parts[#]'


async def _append_to_chat(
    db: AsyncSession,
    project_id: str,
    run_id: str,
    cursor: _Cursor,
    part: Dict[str, Any],
    at: datetime,
) -> None:
    """Append *part* to the run's open chat span, in the database (SQLite's `json_insert`).

    The span's attributes hold every part of the model call so far -- tens of kilobytes on a long
    turn -- and reading them back and rewriting them whole for every streamed line was most of a
    line's cost on the loop. The span is read once per model call, to create it if it is absent;
    after that each part is one statement that appends in the store. Where that statement finds no
    row (a transaction that created it rolled back), it falls back to the read-and-rewrite."""
    span_id = chat_span_id(run_id, cursor.segment)
    deferred = db.sync_session.info.get(_DEFERRED_PARTS)
    if cursor.chat_stored == span_id and deferred is not None:
        # A batch of streamed lines: the parts are appended in one statement per span when the
        # batch is written (`write_deferred_parts`), not one statement per line.
        entry = deferred.setdefault(span_id, ([], [at]))
        entry[0].append(part)
        entry[1][0] = at
        return
    if cursor.chat_stored == span_id:
        result = await db.execute(
            update(TraceSpan)
            .where(TraceSpan.span_id == span_id)
            .values(
                attributes=func.json_insert(
                    TraceSpan.attributes,
                    _PARTS_PATH,
                    func.json(json.dumps(part, default=str, ensure_ascii=False)),
                ),
                end_time=at,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount:
            held = db.sync_session.identity_map.get(
                db.sync_session.identity_key(TraceSpan, span_id)
            )
            if held is not None:
                # Keeps a copy this session holds in step, without marking it changed.
                attributes = dict(held.attributes or {})
                messages = list(attributes.get("gen_ai.output.messages") or [])
                if messages:
                    last = dict(messages[-1])
                    last["parts"] = [*last.get("parts", []), part]
                    messages[-1] = last
                    attributes["gen_ai.output.messages"] = messages
                set_committed_value(held, "attributes", attributes)
                set_committed_value(held, "end_time", at)
            return
    span = await _chat_span(db, project_id, run_id, cursor, at)
    _append_part(span, part, at)
    cursor.chat_stored = span_id


_DEFERRED_PARTS = "aw_deferred_chat_parts"
#: Parts per statement: two arguments each, under SQLite's default limit of 127 per function.
_PARTS_PER_STATEMENT = 50


def defer_chat_parts(db: AsyncSession) -> None:
    """Collect the chat-span parts traced in *db* until `write_deferred_parts` (a batch)."""
    db.sync_session.info[_DEFERRED_PARTS] = {}


async def write_deferred_parts(db: AsyncSession, span_id: Optional[str] = None) -> None:
    """Append every collected part (or *span_id*'s) to its span: one statement per span."""
    deferred = db.sync_session.info.get(_DEFERRED_PARTS)
    if not deferred:
        return
    for key in [span_id] if span_id is not None else list(deferred):
        entry = deferred.pop(key, None)
        if entry is None:
            continue
        parts, (at,) = entry
        for start in range(0, len(parts), _PARTS_PER_STATEMENT):
            arguments: List[Any] = []
            for part in parts[start : start + _PARTS_PER_STATEMENT]:
                arguments += [
                    _PARTS_PATH,
                    func.json(json.dumps(part, default=str, ensure_ascii=False)),
                ]
            result = await db.execute(
                update(TraceSpan)
                .where(TraceSpan.span_id == key)
                .values(attributes=func.json_insert(TraceSpan.attributes, *arguments), end_time=at)
                .execution_options(synchronize_session=False)
            )
            if not result.rowcount:
                logger.warning(
                    "chat span %s was not found; %d trace parts not kept", key, len(parts)
                )
                break


def _append_part(span: TraceSpan, part: Dict[str, Any], at: datetime) -> None:
    attributes = dict(span.attributes or {})
    messages = list(
        attributes.get("gen_ai.output.messages") or [{"role": "assistant", "parts": []}]
    )
    last = dict(messages[-1])
    last["parts"] = [*last.get("parts", []), part]
    messages[-1] = last
    attributes["gen_ai.output.messages"] = messages
    span.attributes = attributes  # reassigned: a JSON column does not see an in-place change
    span.end_time = at


async def _add_event(
    db: AsyncSession, run_id: str, name: str, at: datetime, attributes: Dict[str, Any]
) -> bool:
    """Append an event to *run_id*'s root; False when the run has no trace.

    One statement that appends in the database (SQLite's `json_insert`), never a list read earlier
    and written back: the writer's session and a run's own session both append to the same root,
    and a copy read before the other committed would erase its event (review 0203)."""
    event = {
        "name": name,
        "time": at.isoformat(),
        "attributes": {k: v for k, v in attributes.items() if v is not None},
    }
    result = await db.execute(
        update(TraceSpan)
        .where(TraceSpan.span_id == root_span_id(run_id))
        .values(
            events=func.json_insert(
                TraceSpan.events,
                "$[#]",
                func.json(json.dumps(event, default=str, ensure_ascii=False)),
            )
        )
        .execution_options(synchronize_session=False)
    )
    if not result.rowcount:
        return False
    # A root this session already holds keeps its loaded copy in step, without marking it changed.
    held = db.sync_session.identity_map.get(
        db.sync_session.identity_key(TraceSpan, root_span_id(run_id))
    )
    if held is not None and "events" in held.__dict__:
        set_committed_value(held, "events", [*(held.events or []), event])
    return True


async def observe_output(
    db: AsyncSession,
    *,
    project_id: str,
    run_id: Optional[str],
    kind: Optional[str],
    content: str,
    payload: Optional[Dict[str, Any]],
    at: datetime,
) -> None:
    """Trace one recorded stream event (already scrubbed by `record_agent_output`). Called in
    that function's transaction, before its commit, so the row and the span commit together."""
    if not run_id or not kind:
        return
    cursor = await _cursor(db, run_id)
    if cursor is None:
        return
    data = payload if isinstance(payload, dict) else {}
    if kind in ("text", "thinking"):
        cursor.chat_open = True
        part_type = "text" if kind == "text" else "reasoning"
        await _append_to_chat(
            db, project_id, run_id, cursor, {"type": part_type, "content": content}, at
        )
    elif kind == "tool_use":
        call_id = data.get("call_id") or f"seq-{at.timestamp()}"
        tool = data.get("tool") or "tool"
        cursor.chat_open = True
        await _append_to_chat(
            db,
            project_id,
            run_id,
            cursor,
            {"type": "tool_call", "id": call_id, "name": tool, "arguments": data.get("input")},
            at,
        )
        tool_span = await _existing(db, cursor, tool_span_id(run_id, call_id))
        if tool_span is None:
            cursor.spans_made.add(tool_span_id(run_id, call_id))
            db.add(
                _child(
                    span_id=tool_span_id(run_id, call_id),
                    run_id=run_id,
                    project_id=project_id,
                    parent=root_span_id(run_id),
                    name=f"execute_tool {tool}",
                    operation="execute_tool",
                    start=at,
                    trace_started_at=cursor.trace_started_at,
                    attributes={
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.tool.name": tool,
                        "gen_ai.tool.call.id": call_id,
                        "gen_ai.tool.type": "function",
                        "gen_ai.tool.call.arguments": data.get("input"),
                        "aw.tool.category": data.get("category"),
                        "aw.tool.input_truncated": data.get("truncated") or None,
                    },
                )
            )
    elif kind == "tool_result":
        call_id = data.get("call_id")
        if call_id:
            span_id = tool_span_id(run_id, call_id)
            # A call this run's cursor made in an earlier batch: its result is set in one statement
            # rather than a read of the span first (D3); a span this session holds is set on it.
            ended_in_store = await _end_tool_span(db, cursor, span_id, data, content, at)
            tool_span = None if ended_in_store else await _existing(db, cursor, span_id)
            if tool_span is None and not ended_in_store:
                cursor.spans_made.add(span_id)
                tool = data.get("tool") or "tool"
                tool_span = _child(
                    span_id=span_id,
                    run_id=run_id,
                    project_id=project_id,
                    parent=root_span_id(run_id),
                    name=f"execute_tool {tool}",
                    operation="execute_tool",
                    start=at,
                    trace_started_at=cursor.trace_started_at,
                    attributes={
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.tool.name": tool,
                        "gen_ai.tool.call.id": call_id,
                    },
                )
                db.add(tool_span)
            if tool_span is not None:
                attributes = dict(tool_span.attributes or {})
                attributes.update(_tool_result_attributes(data))
                tool_span.attributes = attributes
                tool_span.end_time = at
                tool_span.ended = True
                if _tool_failed(data):
                    tool_span.status = "error"
                    tool_span.status_message = content
                else:
                    tool_span.status = "ok"
        # A tool's result goes back to the model, so the model call that asked for it is over and
        # the next one starts here.
        if cursor.chat_open:
            # Its parts first, so the call's end follows them, as when each was written at once.
            await write_deferred_parts(db, chat_span_id(run_id, cursor.segment))
            # One statement, not a read of the span's whole attributes to set three columns.
            ended = await db.execute(
                update(TraceSpan)
                .where(TraceSpan.span_id == chat_span_id(run_id, cursor.segment))
                .values(
                    ended=True,
                    end_time=func.coalesce(TraceSpan.end_time, at),
                    status="ok",
                )
                .execution_options(synchronize_session=False)
            )
            if ended.rowcount:
                held = db.sync_session.identity_map.get(
                    db.sync_session.identity_key(TraceSpan, chat_span_id(run_id, cursor.segment))
                )
                if held is not None:
                    set_committed_value(held, "ended", True)
                    set_committed_value(held, "end_time", held.end_time or at)
                    set_committed_value(held, "status", "ok")
                cursor.segment += 1
        cursor.chat_open = False
        cursor.boundary = at
    elif kind == "status":
        phase = data.get("phase") or "status"
        facts = {
            f"aw.status.{key}": value
            for key, value in data.items()
            if key not in ("version", "phase", "summary") and isinstance(value, (str, int, float))
        }
        name = "gen_ai.retry" if phase == "retrying" else f"aw.status.{phase}"
        await _add_event(db, run_id, name, at, {"aw.status.summary": content, **facts})
    elif kind == "error":
        await _add_event(
            db,
            run_id,
            "exception",
            at,
            {
                "exception.type": data.get("code"),
                "exception.message": data.get("message") or content,
                "aw.error.retryable": data.get("retryable"),
            },
        )
    elif kind == "diagnostic":
        await _add_event(
            db,
            run_id,
            "aw.diagnostic",
            at,
            {
                "aw.diagnostic.severity": data.get("severity"),
                "aw.diagnostic.code": data.get("code"),
                "aw.diagnostic.summary": content,
            },
        )


async def record_judge(
    db: AsyncSession,
    *,
    project_id: str,
    run_id: str,
    tool_name: str,
    tool_use_id: str,
    allowed: bool,
    reason: str,
    source: str,
) -> None:
    """Trace one permission decision a run reported (`/permission-decisions`), under its tool's
    span. Allowed decisions are traced too: this is the only place the Hub sees them."""
    root = await db.get(TraceSpan, root_span_id(run_id))
    if root is None:
        return
    at = _now()
    if tool_use_id:
        parent = tool_span_id(run_id, tool_use_id)
        span_id = _span_id("judge", run_id, tool_use_id)
    else:
        # No call id to join on: the latest still-open call of that tool, else the root.
        latest = (
            await db.execute(
                select(TraceSpan.span_id)
                .where(
                    TraceSpan.run_id == run_id,
                    TraceSpan.operation == "execute_tool",
                    TraceSpan.ended.is_(False),
                    TraceSpan.name == f"execute_tool {tool_name}",
                )
                .order_by(TraceSpan.start_time.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        parent = latest or root.span_id
        span_id = _span_id("judge", run_id, tool_name, at.isoformat())
    span = await db.get(TraceSpan, span_id)
    if span is None:
        span = _child(
            span_id=span_id,
            run_id=run_id,
            project_id=project_id,
            parent=parent,
            name=f"aw.judge {tool_name}",
            operation="aw.judge",
            start=at,
            trace_started_at=root.trace_started_at,
            attributes={},
        )
        db.add(span)
    span.attributes = {
        "gen_ai.tool.name": tool_name,
        "gen_ai.tool.call.id": tool_use_id or None,
        "aw.decision.allowed": allowed,
        "aw.decision.reason": redact(run_id, reason),
        "aw.decision.source": source,
    }
    span.attributes = {k: v for k, v in span.attributes.items() if v is not None}
    span.end_time = at
    span.ended = True


async def record_deliveries(
    db: AsyncSession, *, run: Run, entries: Sequence[Any], at: datetime
) -> None:
    """Trace each queued input *run* delivers: from its arrival to this delivery."""
    root_id = root_span_id(run.id)
    started = run.started_at or at
    for entry in entries:
        span_id = _span_id("deliver", run.id, entry.id)
        if await db.get(TraceSpan, span_id) is not None:
            continue
        span = _child(
            span_id=span_id,
            run_id=run.id,
            project_id=run.project_id,
            parent=root_id,
            name="aw.deliver",
            operation="aw.deliver",
            start=min(entry.arrived_at or at, at),
            trace_started_at=started,
            attributes={
                "aw.queue.entry_id": entry.id,
                "aw.queue.origin_type": entry.origin_type,
                "aw.queue.origin_agent": entry.origin_agent,
                "aw.queue.delivery_attempt": (entry.delivery_attempts or 0) + 1,
                "aw.queue.hop_depth": entry.hop_depth,
                "aw.queue.content": redact(run.id, entry.content),
            },
        )
        span.end_time = at
        span.ended = True
        span.status = "ok"
        db.add(span)


_NOT_COMPLETED = {
    "stopped": "stopped by the operator",
    "interrupted": "interrupted",
    "abandoned": "abandoned",
}


async def finish_run(db: AsyncSession, run_id: str, usage: Any = None) -> None:
    """Close *run_id*'s trace when the run ends, in the transaction that records its end.

    Every span still open ends where it last moved (or now); the waits the run opened are read from
    their own rows (`permission_requests`, `questions`) and traced; the root takes the run's
    status, error and usage. Idempotent: a second call rewrites the same rows."""
    cursor = _cursors.pop(run_id, None)
    root = await db.get(TraceSpan, root_span_id(run_id))
    if root is None:
        return
    run = await db.get(Run, run_id)
    now = (run.ended_at if run is not None and run.ended_at else None) or _now()
    started = root.trace_started_at if cursor is None else cursor.trace_started_at

    await db.execute(
        update(TraceSpan)
        .where(
            TraceSpan.run_id == run_id,
            TraceSpan.ended.is_(False),
            TraceSpan.span_id != root.span_id,
        )
        .values(ended=True, end_time=func.coalesce(TraceSpan.end_time, now))
        .execution_options(synchronize_session=False)
    )
    # The turn's last model call answered with text and the run ended normally: it completed.
    if run is not None and run.status != "failed":
        await db.execute(
            update(TraceSpan)
            .where(
                TraceSpan.run_id == run_id,
                TraceSpan.operation == "chat",
                TraceSpan.status == "unset",
            )
            .values(status="ok")
            .execution_options(synchronize_session=False)
        )

    requests = (
        (await db.execute(select(PermissionRequest).where(PermissionRequest.run_id == run_id)))
        .scalars()
        .all()
    )
    for request in requests:
        span_id = _span_id("permission", request.id)
        parent = tool_span_id(run_id, request.tool_use_id) if request.tool_use_id else root.span_id
        span = await db.get(TraceSpan, span_id)
        if span is None:
            span = _child(
                span_id=span_id,
                run_id=run_id,
                project_id=root.project_id,
                parent=parent,
                name=f"aw.permission_wait {request.tool_name}",
                operation="aw.permission_wait",
                start=request.created_at,
                trace_started_at=started,
                attributes={},
            )
            db.add(span)
        span.attributes = {
            k: v
            for k, v in {
                "gen_ai.tool.name": request.tool_name,
                "gen_ai.tool.call.id": request.tool_use_id or None,
                "aw.permission.request_id": request.id,
                "aw.permission.status": request.status,
                "aw.permission.decided_by": request.decided_by,
                "aw.permission.workspace_verdict": (
                    json.dumps(redact(run_id, request.workspace_verdict))
                    if request.workspace_verdict
                    else None
                ),
                # The tool event's own input rule first, so both spans of one call agree (F790).
                "gen_ai.tool.call.arguments": json.dumps(
                    redact(run_id, redact_secrets(request.tool_input or {})), ensure_ascii=False
                ),
            }.items()
            if v is not None
        }
        span.end_time = request.decided_at or now
        span.ended = True
        span.status = "ok" if request.status == "allowed" else "unset"

    questions = (
        (await db.execute(select(Question).where(Question.created_by_run_id == run_id)))
        .scalars()
        .all()
    )
    for question in questions:
        span_id = _span_id("ask", question.id)
        span = await db.get(TraceSpan, span_id)
        if span is None:
            span = _child(
                span_id=span_id,
                run_id=run_id,
                project_id=root.project_id,
                parent=root.span_id,
                name="aw.ask_user",
                operation="aw.ask_user",
                start=question.created_at,
                trace_started_at=started,
                attributes={},
            )
            db.add(span)
        ended_at = question.answered_at or question.declined_at or question.wait_ended_at or now
        span.attributes = {
            k: v
            for k, v in {
                "aw.question.id": question.id,
                "aw.question.header": question.header,
                "aw.question.text": redact(run_id, question.question),
                "aw.question.options": json.dumps(question.options or [], ensure_ascii=False),
                "aw.question.answered": question.answered,
                "aw.question.declined": question.declined,
                "aw.question.answer": redact(run_id, question.answer),
            }.items()
            if v is not None
        }
        span.end_time = max(ended_at, question.created_at)
        span.ended = True

    attributes = dict(root.attributes or {})
    if run is not None:
        attributes["aw.run.status"] = run.status
        if run.exit_code is not None:
            attributes["aw.run.exit_code"] = run.exit_code
        if run.snapshot_commit_sha:
            attributes["aw.run.snapshot_commit"] = run.snapshot_commit_sha
        if run.runner_version:
            attributes["aw.runner.version"] = run.runner_version
        if run.session_id:
            attributes["aw.provider.session_id"] = run.session_id
        if run.task_id:
            attributes["aw.task.id"] = run.task_id
    if usage is not None:
        for key, field in (
            ("gen_ai.response.model", "model"),
            ("gen_ai.usage.input_tokens", "input_tokens"),
            ("gen_ai.usage.output_tokens", "output_tokens"),
            ("aw.usage.total_tokens", "total_tokens"),
            ("aw.usage.cache_read_tokens", "cache_read_tokens"),
            ("aw.usage.cache_write_tokens", "cache_write_tokens"),
            ("aw.usage.reasoning_tokens", "reasoning_tokens"),
            ("aw.usage.api_equivalent_usd_micros", "api_equivalent_usd_micros"),
        ):
            value = getattr(usage, field, None)
            if value is not None:
                attributes[key] = value
        attributes["aw.usage.status"] = getattr(usage, "status", None)
    root.attributes = {k: v for k, v in attributes.items() if v is not None}
    root.end_time = now
    root.ended = True
    if run is not None and run.status == "failed":
        root.status = "error"
        root.status_message = redact(run_id, run.error) if run.error else "run failed"
    elif run is not None and run.status in _NOT_COMPLETED:
        # OTel keeps `error` for failures: a run that was cut short ended, but did not succeed.
        root.status = "unset"
        root.status_message = _NOT_COMPLETED[run.status]
    else:
        root.status = "ok"


def forget(run_id: str) -> None:
    _cursors.pop(run_id, None)


# --- worker invocations -----------------------------------------------------------------------


def worker_span(
    *,
    invocation_id: str,
    project_id: str,
    kind: str,
    cli: str,
    model: Optional[str],
    conversation_id: Optional[str],
    prompt: Optional[str],
    result: Any,
    ended_at: Optional[datetime] = None,
) -> TraceSpan:
    """The one span of a worker invocation's trace, for `record_invocation` to add beside it."""
    end = ended_at or _now()
    duration = getattr(result, "duration_ms", None)
    start = end - timedelta(milliseconds=duration) if duration else end
    usage = getattr(result, "usage", None)
    answer = getattr(result, "answer_text", None)
    attributes: Dict[str, Any] = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": PROVIDERS.get(cli, cli),
        "gen_ai.request.model": model,
        "gen_ai.conversation.id": conversation_id,
        "aw.worker.kind": kind,
        "aw.worker.invocation_id": invocation_id,
        "aw.worker.outcome": getattr(result, "outcome", None),
        "aw.runner.cli": cli,
        "aw.worker.exit_code": getattr(result, "exit_code", None),
    }
    if prompt is not None:
        attributes["gen_ai.input.messages"] = redact(None, _text_message("user", prompt))
    if answer is not None:
        attributes["gen_ai.output.messages"] = redact(None, _text_message("assistant", answer))
    if usage is not None:
        for key, field in (
            ("gen_ai.usage.input_tokens", "input_tokens"),
            ("gen_ai.usage.output_tokens", "output_tokens"),
            ("aw.usage.cache_read_tokens", "cache_read_tokens"),
            ("aw.usage.cache_write_tokens", "cache_write_tokens"),
            ("aw.usage.reasoning_tokens", "reasoning_tokens"),
            ("aw.usage.cost_usd_micros", "cost_usd_micros"),
        ):
            value = getattr(usage, field, None)
            if value is not None:
                attributes[key] = value
    ok = getattr(result, "outcome", None) == "ok"
    error = getattr(result, "error", None)
    return TraceSpan(
        span_id=_span_id("worker", invocation_id),
        trace_id=trace_id_for_worker(invocation_id),
        parent_span_id=None,
        project_id=project_id,
        run_id=None,
        name=f"chat {model}" if model else f"chat {cli}",
        operation="chat",
        status="ok" if ok else "error",
        status_message=None if ok else redact(None, error or getattr(result, "outcome", "")),
        start_time=start,
        end_time=end,
        ended=True,
        trace_started_at=start,
        attributes={k: v for k, v in attributes.items() if v is not None},
        events=[],
    )


# --- the Hub's own work: the span queue (everything-the-hub-does-is-in-a-trace, D1-D4) ---------


@dataclass
class PendingSpan:
    """A span of the Hub's own work, held in memory until the writer stores it.

    A span with `run_id` set nests in that run's trace (D4): the writer copies the run's trace id
    and start and parents it under the run's tool call open at `start_time`, else the run's root.
    Any other span is the root of a trace of its own."""

    project_id: str
    name: str
    operation: str
    start_time: datetime
    attributes: Dict[str, Any] = field(default_factory=dict)
    events: List[Dict[str, Any]] = field(default_factory=list)
    end_time: Optional[datetime] = None
    status: str = "unset"
    status_message: Optional[str] = None
    run_id: Optional[str] = None
    span_id: str = field(default_factory=lambda: secrets.token_hex(8))
    trace_id: str = field(default_factory=lambda: secrets.token_hex(16))
    #: Writer passes a locked database refused this span (`flush_spans`).
    write_attempts: int = 0
    #: Handed to the writer (`enqueue`): what is appended now would never be written (D5).
    enqueued: bool = False
    #: Recorded even if its request would not be (a read that emitted an event, D5).
    keep: bool = False
    #: The span this one is a child of (a command under its request or work, D6): written in its
    #: parent's trace, with it, or not at all.
    parent: Optional["PendingSpan"] = None
    #: Children waiting for this span to be handed to the writer (`enqueue` hands them too).
    children: List["PendingSpan"] = field(default_factory=list)
    #: Not a span: its events go on its run's root (a log record a run's executor emitted, D7).
    attach: bool = False


@dataclass(frozen=True)
class RunTrace:
    """The current trace while a run's executor works (D5): the run's root, already written, so
    what attaches to it goes on the row, in the attaching session."""

    project_id: str
    run_id: str


#: Spans waiting for the writer; past `MAX_QUEUE` a span is dropped and counted, never waited on.
MAX_QUEUE = 10_000
#: Seconds between the writer's passes.
WRITE_INTERVAL_SECONDS = 1.0
_queue: List[PendingSpan] = []
#: Spans that could not be written, per project, since this process started (the settings show it).
_dropped: Dict[str, int] = {}
#: Projects that record the operator's routine reads (`trace_settings.record_reads`): read by the
#: request path, which never queries for it, and refreshed by the writer and the settings route.
_record_reads: Dict[str, bool] = {}

Current = Optional[PendingSpan | RunTrace]
_current: ContextVar[Current] = ContextVar("aw_current_span", default=None)


def current_span() -> Current:
    """The span of the work this code runs inside (a request, a run), if any (D2)."""
    return _current.get()


def set_current(span: Current) -> Token:
    return _current.set(span)


def reset_current(token: Token) -> None:
    _current.reset(token)


T = TypeVar("T")
F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


async def within_run(project_id: str, run_id: str, work: Awaitable[T]) -> T:
    """Await *work* with *run_id*'s trace current (D5): the run's executor, so what it records
    lands on the run's trace instead of the request that started it (which it would inherit)."""
    token = set_current(RunTrace(project_id=project_id, run_id=run_id))
    try:
        return await work
    finally:
        reset_current(token)


def _failure(exc: BaseException) -> str:
    return str(redact(None, f"{type(exc).__name__}: {exc}"))[:2000]


class Work:
    """A trace of the Hub's own background work (D6, `background-work-is-a-trace`): an `aw.work`
    span naming *kind*, current while the work runs, so the events it emits and the commands it
    runs land on it rather than on whatever spawned it. A context manager, sync or async.

    Its own trace's root, except inside other work, where it is a child (a batch's distils are in
    the batch's trace). Started inside a request or a run, it names that as `aw.caused_by.*`.
    Handed to the writer when it ends, however it ends; an exception marks it an error and goes on.
    *quiet* work (a pass that often finds nothing to do) is recorded only if something happened in
    it: an event, a command, child work, an error."""

    def __init__(self, kind: str, project_id: str, *, quiet: bool = False, **attributes: Any):
        self.quiet = quiet
        self.parent: Current = current_span()
        caused_by: Dict[str, Any] = {}
        if isinstance(self.parent, RunTrace):
            caused_by["aw.caused_by.run.id"] = self.parent.run_id
        elif isinstance(self.parent, PendingSpan) and self.parent.operation != "aw.work":
            caused_by["aw.caused_by.span.id"] = self.parent.span_id
        self.span = PendingSpan(
            project_id=project_id,
            name=kind,
            operation="aw.work",
            start_time=_now(),
            attributes={
                "aw.work.kind": kind,
                "aw.project.id": project_id,
                **caused_by,
                **attributes,
            },
        )
        self._token: Optional[Token] = None

    def __enter__(self) -> PendingSpan:
        self._token = set_current(self.span)
        return self.span

    def __exit__(self, exc_type, exc, traceback) -> None:
        span = self.span
        if exc is not None:
            span.status = "error"
            span.status_message = _failure(exc)
        if self._token is not None:
            reset_current(self._token)
        span.end_time = _now()
        if self.quiet and span.status != "error" and not span.events and not span.children:
            return
        try:
            parent = self.parent
            if (
                isinstance(parent, PendingSpan)
                and parent.operation == "aw.work"
                and not parent.enqueued
            ):
                span.parent = parent
                parent.children.append(span)
            else:
                enqueue(span)
        except Exception:  # noqa: BLE001 -- recording work never fails it (D1)
            logger.debug("recording a work span failed", exc_info=True)

    async def __aenter__(self) -> PendingSpan:
        return self.__enter__()

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        self.__exit__(exc_type, exc, traceback)


def work(kind: str, project_id: str, *, quiet: bool = False, **attributes: Any) -> Work:
    """`with traces.work("check_run", project_id, **attrs):` -- see `Work`."""
    return Work(kind, project_id, quiet=quiet, **attributes)


async def within_work(kind: str, project_id: str, job: Awaitable[T], **attributes: Any) -> T:
    """Await *job* inside `work(kind, ...)`: for a `create_task` site, `within_run`'s shape."""
    async with work(kind, project_id, **attributes):
        return await job


def traced_work(
    kind: str, *, quiet: bool = False, attributes: Optional[Dict[str, str]] = None
) -> Callable[[F], F]:
    """Decorate an async function whose `project_id` argument names its project as `work(kind)`;
    *attributes* maps a span attribute to the argument whose value it records."""

    def decorate(function: F) -> F:
        signature = inspect.signature(function)

        @functools.wraps(function)
        async def traced(*args: Any, **kwargs: Any) -> Any:
            try:
                arguments = signature.bind_partial(*args, **kwargs).arguments
                project_id = str(arguments.get("project_id") or "")
                named = {key: arguments.get(arg) for key, arg in (attributes or {}).items()}
            except Exception:  # noqa: BLE001 -- the call itself reports a bad binding
                return await function(*args, **kwargs)
            async with work(kind, project_id, quiet=quiet, **named):
                return await function(*args, **kwargs)

        return traced  # type: ignore[return-value]

    return decorate


def annotate(*, kind: Optional[str] = None, **attributes: Any) -> None:
    """Name what the current work turned out to be (a job firing that is a loop's tick)."""
    span = current_span()
    if not isinstance(span, PendingSpan) or span.operation != "aw.work" or span.enqueued:
        return
    if kind:
        span.name = kind
        span.attributes["aw.work.kind"] = kind
    span.attributes.update(attributes)


def _command_name(args: Sequence[str]) -> str:
    """`git merge-tree`: the program and its first word that is not an option (`-c x=y` skipped),
    else its first option (`git --version`)."""
    if not args:
        return "command"
    program = os.path.basename(str(args[0]))
    rest = iter(args[1:])
    for word in rest:
        if word in ("-c", "-C"):
            next(rest, None)
        elif not str(word).startswith("-"):
            return f"{program} {word}"
    return f"{program} {args[1]}" if len(args) > 1 else program


@contextmanager
def command(
    args: Sequence[str] | str, *, name: Optional[str] = None
) -> Iterator[Optional[PendingSpan]]:
    """A command the Hub runs, as an `aw.command` child of the current trace (D6,
    `a-command-the-hub-runs-is-a-span`): its redacted arguments, its duration, and through
    `exited` its exit code, an error on a non-zero one. Yields `None`, recording nothing, where no
    trace is current. Safe in a thread: `asyncio.to_thread` copies the current span with it."""
    parent = current_span()
    if parent is None or (isinstance(parent, PendingSpan) and parent.enqueued):
        yield None
        return
    argv = [args] if isinstance(args, str) else [str(a) for a in args]
    span = PendingSpan(
        project_id=parent.project_id,
        name=(name or _command_name(argv))[:256],
        operation="aw.command",
        start_time=_now(),
        attributes={"process.command_args": redact(parent.run_id, argv)},
        run_id=parent.run_id,
    )
    try:
        yield span
    except BaseException as exc:
        span.status = "error"
        span.status_message = _failure(exc)
        code = getattr(exc, "returncode", None)
        if isinstance(code, int):
            span.attributes["process.exit.code"] = code
        raise
    finally:
        span.end_time = _now()
        try:
            if isinstance(parent, RunTrace):
                enqueue(span)  # the writer nests it under the run's tool call, as a request (D4)
            elif not parent.enqueued:
                span.parent = parent
                parent.children.append(span)
        except Exception:  # noqa: BLE001 -- recording a command never fails it (D1)
            logger.debug("recording a command span failed", exc_info=True)


def exited(
    span: Optional[PendingSpan],
    code: Optional[int],
    *,
    why: str = "",
    ok_codes: Sequence[int] = (0,),
) -> None:
    """Record a command's exit (*code* `None`: it did not exit by itself, e.g. a timeout).

    An exit in *ok_codes* is an answer, not a failure (`git rev-parse --verify --quiet` exits 1
    for "absent"): its code is recorded and the span is not an error."""
    if span is None:
        return
    if code is not None:
        span.attributes["process.exit.code"] = code
    if code not in ok_codes:
        span.status = "error"
        span.status_message = why or (f"exit code {code}" if code is not None else "did not exit")
    elif span.status == "unset":
        span.status = "ok"


class GitAnswers:
    """Git's answers to read-only questions, asked before a transaction's first write and given
    back inside it (`approved-work-merges-in-batches`, D3).

    SQLite takes the write lock at a transaction's first write and holds it until the commit, so
    git asked after that write makes every other writer wait for it. Approval asks its git while
    nothing is written yet (`asking_git_first`) and its gate reads the same answers once it has
    written (`answering_from`). A question not asked first is asked for real, as before.
    """

    def __init__(self) -> None:
        self._answers: Dict[Any, subprocess.CompletedProcess] = {}
        self.replaying = False
        self.misses: List[List[str]] = []

    @staticmethod
    def key(args: Sequence[str], kwargs: Dict[str, Any]) -> Optional[Tuple[Any, ...]]:
        if not args or "git" not in os.path.basename(str(args[0])).lower():
            return None
        return (str(kwargs.get("cwd")), tuple(str(a) for a in args), kwargs.get("input"))

    def get(self, key: Any) -> Optional[subprocess.CompletedProcess]:
        return self._answers.get(key)

    def keep(self, key: Any, result: subprocess.CompletedProcess) -> None:
        self._answers[key] = result


_git_answers: "ContextVar[Optional[GitAnswers]]" = ContextVar("aw_git_answers", default=None)


@contextmanager
def asking_git_first(answers: GitAnswers) -> Iterator[GitAnswers]:
    """Every git command run in this context (threads included) keeps its answer in *answers*."""
    token = _git_answers.set(answers)
    try:
        yield answers
    finally:
        _git_answers.reset(token)


@contextmanager
def answering_from(answers: Optional[GitAnswers]) -> Iterator[None]:
    """A git command run in this context that was asked first is answered from *answers*."""
    if answers is None:
        yield
        return
    answers.replaying = True
    token = _git_answers.set(answers)
    try:
        yield
    finally:
        _git_answers.reset(token)
        answers.replaying = False


def run(
    args: Sequence[str], *, ok_codes: Sequence[int] = (0,), **kwargs: Any
) -> subprocess.CompletedProcess:
    """`subprocess.run(args, **kwargs)`, recorded as a `command` span, with no console window.
    *ok_codes* are the exit codes that are an answer, not an error on the span."""
    answers = _git_answers.get()
    key = GitAnswers.key(args, kwargs) if answers is not None else None
    if answers is not None and key is not None and answers.replaying:
        known = answers.get(key)
        if known is not None:
            return known
        answers.misses.append([str(a) for a in args])
    with command(args) as span:
        result = subprocess.run(  # noqa: S603 -- the caller's argv, as before
            args, **{**no_console_kwargs(), **kwargs}
        )
        exited(span, result.returncode, ok_codes=ok_codes)
    if answers is not None and key is not None:
        answers.keep(key, result)
    return result


#: The bound on an event's data stored on a span (D5), in characters of its JSON.
EVENT_DATA_LIMIT = 8 * 1024


def _event_record(
    run_id: Optional[str],
    *,
    event_id: str,
    event_type: str,
    data: Optional[Dict[str, Any]],
    agent: Optional[str],
    severity: str,
    loop_id: Optional[str],
    at: datetime,
) -> Dict[str, Any]:
    text = json.dumps(redact(run_id, data or {}), default=str, ensure_ascii=False)
    if len(text) > EVENT_DATA_LIMIT:
        text = text[:EVENT_DATA_LIMIT] + "... [truncated]"
    attributes = {
        "aw.event.id": event_id,
        "aw.event.severity": severity,
        "aw.agent": agent,
        "aw.loop.id": loop_id,
        "aw.event.data": text,
    }
    return {
        "name": event_type,
        "time": at.isoformat(),
        "attributes": {k: v for k, v in attributes.items() if v is not None},
    }


_STAGED = "aw_trace_staged_events"
_COMMITTED = "aw_trace_committed"


def _on_commit(
    session: AsyncSession, span: PendingSpan, record: Dict[str, Any], project_id: str
) -> None:
    """Put *record* on the request's *span* once the transaction staging its event commits.

    The span is in memory, outside the transaction, so an event appended at once stayed on the
    trace when its savepoint or transaction rolled back (review 0203: a flow refused as empty
    showed `loop_created` for a loop that never existed). Staged on the session instead: a
    savepoint's rollback drops what it staged, a commit attaches what is left, and a session closed
    without committing attaches nothing."""
    sync = session.sync_session
    owner = sync.get_nested_transaction() or sync.get_transaction()
    if _STAGED not in sync.info:
        sync.info[_STAGED] = []
        sa_event.listen(sync, "after_soft_rollback", _drop_rolled_back)
        sa_event.listen(sync, "after_commit", _mark_committed)
        sa_event.listen(sync, "after_transaction_end", _attach_committed)
    sync.info[_STAGED].append((owner, span, record, project_id))


def _within(owner: Any, transaction: Any) -> bool:
    while owner is not None:
        if owner is transaction:
            return True
        owner = owner.parent
    return False


def _drop_rolled_back(sync: Any, previous_transaction: Any) -> None:
    sync.info[_STAGED] = [
        entry for entry in sync.info[_STAGED] if not _within(entry[0], previous_transaction)
    ]


def _mark_committed(sync: Any) -> None:
    sync.info[_COMMITTED] = True


def _attach_committed(sync: Any, transaction: Any) -> None:
    if transaction.parent is not None:
        return
    committed = sync.info.pop(_COMMITTED, False)
    staged = sync.info[_STAGED]
    mine = [entry for entry in staged if _within(entry[0], transaction)]
    sync.info[_STAGED] = [entry for entry in staged if not _within(entry[0], transaction)]
    if not committed:
        return
    for _, span, record, project_id in mine:
        try:
            if not span.enqueued:
                span.events.append(record)
                span.keep = True
                span.project_id = span.project_id or project_id
                continue
            # The request was handed to the writer before its transaction committed (work it
            # spawned): the event is a short trace of its own, as with no request current.
            at = datetime.fromisoformat(record["time"])
            enqueue(
                PendingSpan(
                    project_id=project_id,
                    name=record["name"][:256],
                    operation="aw.event",
                    start_time=at,
                    end_time=at,
                    attributes={"aw.event.type": record["name"], "aw.project.id": project_id},
                    events=[record],
                )
            )
        except Exception:  # noqa: BLE001 -- an event's trace never stops the event (D5)
            logger.debug("putting a committed event in a trace failed", exc_info=True)


async def record_event(
    session: AsyncSession,
    *,
    project_id: str,
    event_id: str,
    event_type: str,
    data: Optional[Dict[str, Any]],
    agent: Optional[str],
    severity: str,
    loop_id: Optional[str],
) -> None:
    """Put the event `persist_event` is writing in a trace (D5, `every-event-is-in-a-trace`).

    On the current request's span while it is still being recorded, once *session* commits; on the
    run's root while a run's executor is current; else a short ended `aw.event` span of its own,
    staged in *session* so the event and its span commit together."""
    at = _now()
    current = current_span()

    def _record(run_id: Optional[str]) -> Dict[str, Any]:
        return _event_record(
            run_id,
            event_id=event_id,
            event_type=event_type,
            data=data,
            agent=agent,
            severity=severity,
            loop_id=loop_id,
            at=at,
        )

    if isinstance(current, PendingSpan) and not current.enqueued:
        _on_commit(session, current, _record(current.run_id), project_id)
        return
    if isinstance(current, RunTrace) and current.project_id == project_id:
        attached = _record(current.run_id)["attributes"]
        if await _add_event(session, current.run_id, event_type, at, attached):
            return
    record = _record(None)
    attributes = {
        "aw.event.type": event_type,
        "aw.event.id": event_id,
        "aw.event.severity": severity,
        "aw.project.id": project_id,
        "aw.agent": agent,
        "aw.loop.id": loop_id,
    }
    session.add(
        TraceSpan(
            span_id=secrets.token_hex(8),
            trace_id=secrets.token_hex(16),
            parent_span_id=None,
            project_id=project_id,
            run_id=None,
            name=event_type[:256],
            operation="aw.event",
            status="error" if severity == "error" else "unset",
            start_time=at,
            end_time=at,
            ended=True,
            trace_started_at=at,
            attributes={k: v for k, v in attributes.items() if v is not None},
            events=[record],
        )
    )


#: The Hub's loggers: a WARNING-or-higher record any of them emits goes on its trace (D7).
HUB_LOGGER = "hub"
LOG_LEVEL = logging.WARNING


#: OTLP SeverityNumber for each logging level (WARN 13, ERROR 17, FATAL 21).
_SEVERITY_NUMBER = {logging.WARNING: 13, logging.ERROR: 17, logging.CRITICAL: 21}
_formatter = logging.Formatter()


def _bounded(text: str) -> str:
    return text if len(text) <= EVENT_DATA_LIMIT else text[:EVENT_DATA_LIMIT] + "... [truncated]"


def _log_event(run_id: Optional[str], record: logging.LogRecord) -> Dict[str, Any]:
    """A `log` span event: severity, logger, message and an exception's type, message and
    traceback, each redacted as span content is and bounded to `EVENT_DATA_LIMIT`."""
    attributes: Dict[str, Any] = {
        "log.severity": record.levelname,
        "log.severity_number": _SEVERITY_NUMBER.get(record.levelno, 13),
        "log.logger": record.name,
        "log.body": _bounded(str(redact(run_id, record.getMessage()))),
    }
    if record.exc_info and record.exc_info[0] is not None:
        exc_type, exc, _ = record.exc_info
        attributes["exception.type"] = exc_type.__name__
        attributes["exception.message"] = _bounded(str(redact(run_id, str(exc))))
        trace = _formatter.formatException(record.exc_info)
        attributes["exception.stacktrace"] = _bounded(str(redact(run_id, trace)))
    return {
        "name": "log",
        "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
        "attributes": attributes,
    }


def record_log(record: logging.LogRecord) -> None:
    """Put a WARNING-or-higher *record* on the current trace (D7, `hub-warnings-are-on-their-
    trace`): on the current request's or work's span while it is still being recorded (a read
    that warned is kept, like one that emitted an event); on the run's root while a run's executor
    is current, through the writer. With no trace current, or one already handed to the writer, it
    is not stored: stderr still has it."""
    current = current_span()
    if isinstance(current, PendingSpan) and not current.enqueued:
        current.events.append(_log_event(current.run_id, record))
        current.keep = True
    elif isinstance(current, RunTrace):
        at = _now()
        enqueue(
            PendingSpan(
                project_id=current.project_id,
                name="log",
                operation="log",
                start_time=at,
                end_time=at,
                run_id=current.run_id,
                events=[_log_event(current.run_id, record)],
                attach=True,
            )
        )


class TraceLogHandler(logging.Handler):
    """`record_log` as a handler on the `hub` logger. It never raises and never logs.

    A handler on `hub` makes the logging module stop falling back to `logging.lastResort` for the
    Hub's records when nothing else handles them (before the root logger is configured, the
    database line `main._log_database_before_opening` prints relies on it), so this handler passes
    such a record on to `lastResort` itself."""

    def __init__(self) -> None:
        super().__init__(level=LOG_LEVEL)

    def emit(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(Exception):  # a trace never fails the work that logged
            record_log(record)
        if not _handled_elsewhere(record, self):
            last = logging.lastResort
            if last is not None and record.levelno >= last.level:
                last.handle(record)

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802 -- logging's name
        pass


def _handled_elsewhere(record: logging.LogRecord, own: logging.Handler) -> bool:
    logger_: Optional[logging.Logger] = logging.getLogger(record.name)
    while logger_ is not None:
        if any(handler is not own for handler in logger_.handlers):
            return True
        if not logger_.propagate:
            return False
        logger_ = logger_.parent  # type: ignore[assignment]
    return False


def install_log_handler() -> None:
    """Attach one `TraceLogHandler` to the `hub` logger (idempotent)."""
    hub_logger = logging.getLogger(HUB_LOGGER)
    if not any(isinstance(handler, TraceLogHandler) for handler in hub_logger.handlers):
        hub_logger.addHandler(TraceLogHandler())


def records_reads(project_id: str) -> bool:
    return _record_reads.get(project_id, False)


def set_record_reads(project_id: str, value: bool) -> None:
    _record_reads[project_id] = bool(value)


def dropped_spans(project_id: str) -> int:
    return _dropped.get(project_id, 0)


def _drop(spans: Iterable[PendingSpan]) -> None:
    for span in spans:
        _dropped[span.project_id] = _dropped.get(span.project_id, 0) + 1


def _tree(span: PendingSpan) -> Iterator[PendingSpan]:
    """*span* and its children, each after its parent, the writer's order."""
    yield span
    for child in span.children:
        child.project_id = span.project_id
        child.run_id = span.run_id
        yield from _tree(child)


def enqueue(span: PendingSpan) -> None:
    """Hand *span*, then its children, to the writer. Never blocks and never raises into the
    caller's work. A full queue drops a span with its children: a child is never written alone."""
    spans = list(_tree(span))
    for pending in spans:
        pending.enqueued = True
        pending.children = []
    if len(_queue) + len(spans) > MAX_QUEUE:
        _drop(spans)
        return
    _queue.extend(spans)


def reset_spans() -> None:
    """Forget every queued span and count (a fresh database: the test suite's reset)."""
    _queue.clear()
    _dropped.clear()
    _record_reads.clear()


async def _tool_span_during(
    db: AsyncSession, run_id: str, start: datetime, end: datetime
) -> Optional[str]:
    """The run's newest tool call whose span overlaps [*start*, *end*] (D4).

    Overlap rather than "open when the request began": the runner's stream can deliver a tool
    call's line after the call into the Hub has started (measured on Claude: 50 ms later), and a
    tool span starts when its line is recorded. One that overlaps the request was recorded by the
    time the request ended, so the writer, which runs later, always sees it."""
    return (
        await db.execute(
            select(TraceSpan.span_id)
            .where(
                TraceSpan.run_id == run_id,
                TraceSpan.operation == "execute_tool",
                TraceSpan.start_time <= end,
                or_(TraceSpan.ended.is_(False), TraceSpan.end_time >= start),
            )
            .order_by(TraceSpan.start_time.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _write_spans(batch: Sequence[PendingSpan]) -> None:
    """Store *batch* in one transaction: the writer's only database write."""
    from .db.engine import async_session_factory

    async with async_session_factory() as db:
        #: Where each span of the batch was written: its children go in the same trace.
        placed: Dict[str, Tuple[str, datetime]] = {}
        for pending in batch:
            if pending.attach:
                if pending.run_id:
                    for event in pending.events:
                        await _add_event(
                            db,
                            pending.run_id,
                            event["name"],
                            datetime.fromisoformat(event["time"]),
                            event["attributes"],
                        )
                continue
            parent: Optional[str] = None
            trace_id, trace_started_at = pending.trace_id, pending.start_time
            if pending.parent is not None:
                where = placed.get(pending.parent.span_id)
                if where is None and pending.parent.run_id is None:
                    where = (pending.parent.trace_id, pending.parent.start_time)
                if where is None:
                    continue  # its parent was not written; a child is never a trace of its own
                trace_id, trace_started_at = where
                parent = pending.parent.span_id
            elif pending.run_id:
                root = await db.get(TraceSpan, root_span_id(pending.run_id))
                if root is None:
                    continue  # a run with no trace; its request is never a trace of its own
                trace_id, trace_started_at = root.trace_id, root.trace_started_at
                end = pending.end_time or pending.start_time
                parent = (
                    await _tool_span_during(db, pending.run_id, pending.start_time, end)
                    or root.span_id
                )
            placed[pending.span_id] = (trace_id, trace_started_at)
            db.add(
                TraceSpan(
                    span_id=pending.span_id,
                    trace_id=trace_id,
                    parent_span_id=parent,
                    project_id=pending.project_id,
                    run_id=pending.run_id,
                    name=pending.name[:256],
                    operation=pending.operation,
                    status=pending.status,
                    status_message=pending.status_message,
                    start_time=pending.start_time,
                    end_time=pending.end_time or pending.start_time,
                    ended=True,
                    trace_started_at=trace_started_at,
                    attributes={k: v for k, v in pending.attributes.items() if v is not None},
                    events=list(pending.events),
                )
            )
        await db.commit()


#: Passes a batch the locked database refused is offered again before it is dropped.
LOCKED_ATTEMPTS = 3


def _locked(exc: BaseException) -> bool:
    return isinstance(exc, OperationalError) and "database is locked" in str(exc)


async def flush_spans() -> int:
    """Write every queued span now. Returns how many were handed to the store.

    A batch the database refused because another writer held it past the busy timeout goes back on
    the queue for the next pass (a run's start can hold it that long), up to `LOCKED_ATTEMPTS`
    passes; any other failure, or the last of those, is logged and counted as dropped. Never
    raised."""
    if not _queue:
        return 0
    # A command span nests under the run's tool call by that call's row, which is written with the
    # stream's line (`output_recording.stream_agent_output`, batched): write the lines first.
    from .output_recording import flush_streamed

    try:
        await flush_streamed()
    except Exception:  # noqa: BLE001 -- the spans are written either way
        logger.warning("writing streamed output before the spans failed", exc_info=True)
    batch = list(_queue)
    _queue.clear()
    try:
        await _write_spans(batch)
    except Exception as exc:  # noqa: BLE001 -- a span write must never reach the work it records
        dropped = batch
        if _locked(exc):
            for span in batch:
                span.write_attempts += 1
            retry = [span for span in batch if span.write_attempts < LOCKED_ATTEMPTS]
            room = max(0, MAX_QUEUE - len(_queue))
            _queue[:0] = retry[:room]  # ahead of what arrived meanwhile: oldest first
            dropped = [span for span in batch if span.write_attempts >= LOCKED_ATTEMPTS]
            dropped += retry[room:]
        _drop(dropped)
        logger.warning(
            "writing %d trace spans failed (%s); %d dropped, the rest retried",
            len(batch),
            type(exc).__name__,
            len(dropped),
            exc_info=not _locked(exc),
        )
        return 0
    return len(batch)


async def _refresh_record_reads() -> None:
    from .db.engine import async_session_factory

    async with async_session_factory() as db:
        rows = (
            await db.execute(select(TraceSettings.project_id, TraceSettings.record_reads))
        ).all()
    for project_id, value in rows:
        _record_reads[project_id] = bool(value)


async def run_span_writer() -> None:
    """The lifespan writer (D1): drain the queue every `WRITE_INTERVAL_SECONDS` until cancelled,
    then once more, so a clean shutdown loses nothing queued."""
    try:
        await _refresh_record_reads()
    except Exception:  # noqa: BLE001 -- reads stay unrecorded until the next refresh
        logger.warning("reading the trace settings failed", exc_info=True)
    try:
        while True:
            await asyncio.sleep(WRITE_INTERVAL_SECONDS)
            await flush_spans()
    finally:
        await flush_spans()


# --- reading ----------------------------------------------------------------------------------


def span_dict(span: TraceSpan) -> Dict[str, Any]:
    return {
        "span_id": span.span_id,
        "trace_id": span.trace_id,
        "parent_span_id": span.parent_span_id,
        "name": span.name,
        "operation": span.operation,
        "status": span.status,
        "status_message": span.status_message,
        "start_time": span.start_time.isoformat(),
        "end_time": span.end_time.isoformat() if span.end_time else None,
        "ended": bool(span.ended),
        "attributes": span.attributes or {},
        "events": span.events or [],
    }


#: What a trace is, by its root's operation; a run's (`invoke_agent`) is told by its run id.
_KINDS = {"chat": "worker", "aw.request": "request", "aw.event": "event", "aw.work": "work"}


def trace_kind(root: TraceSpan) -> str:
    return "run" if root.run_id else _KINDS.get(root.operation, root.operation)


def _summary(root: TraceSpan, span_count: int) -> Dict[str, Any]:
    attributes = root.attributes or {}
    return {
        "trace_id": root.trace_id,
        "root_span_id": root.span_id,
        "run_id": root.run_id,
        "name": root.name,
        "operation": root.operation,
        "kind": trace_kind(root),
        "agent": attributes.get("gen_ai.agent.name"),
        "conversation_id": attributes.get("gen_ai.conversation.id"),
        "task_id": attributes.get("aw.task.id"),
        "model": attributes.get("gen_ai.request.model"),
        "worker_kind": attributes.get("aw.worker.kind"),
        "run_status": attributes.get("aw.run.status"),
        "initiator": attributes.get("aw.run.initiator"),
        "status": root.status,
        "status_message": root.status_message,
        "start_time": root.start_time.isoformat(),
        "end_time": root.end_time.isoformat() if root.end_time else None,
        "ended": bool(root.ended),
        "span_count": span_count,
    }


#: Run statuses that count as an error in the traces view (a stopped run is one; a failed tool
#: call inside a completed run is not).
_ERROR_RUN_STATUSES = frozenset({"failed", "cancelled", "interrupted", "stopped"})


def _error_kind(status: Optional[str], run_status: Optional[str]) -> Optional[str]:
    """Why a trace counts as an error (FR-6): `failed`, `stopped` (cancelled or interrupted too),
    `trace_error` (its root ended in error), or None. A completed run with a failed tool call
    inside it is not one: that is a child span's status, never the root's."""
    if run_status == "failed":
        return "failed"
    if run_status in _ERROR_RUN_STATUSES:
        return "stopped"
    if status == "error":
        return "trace_error"
    return None


def _cost_state(run_status: Optional[str], usage: Optional[TurnUsage], ended: bool) -> str:
    """A run's cost as the view says it (FR-14): `measured`, `running` (no cost yet, and not
    unpriced either), or `unpriced` (it finished and the Hub could not measure it)."""
    if usage is not None and usage.api_equivalent_usd_micros is not None:
        return "measured"
    if run_status == "running" or (usage is None and not ended):
        return "running"
    return "unpriced"


async def _describe_runs(
    db: AsyncSession, project_id: str, summaries: List[Dict[str, Any]]
) -> None:
    """Add to each run's summary what its row shows: model, task reference and title (or that the
    task no longer exists), conversation title, cost (or why there is none) and whether it counts
    as an error. Other kinds of trace are left as they are."""
    runs = [s for s in summaries if s["run_id"]]
    for summary in summaries:
        summary["is_error"] = _error_kind(summary["status"], summary["run_status"]) is not None
    if not runs:
        return
    run_ids = [s["run_id"] for s in runs]
    usage = {
        u.run_id: u
        for u in (await db.execute(select(TurnUsage).where(TurnUsage.run_id.in_(run_ids))))
        .scalars()
        .all()
    }
    run_rows = {
        r.id: r for r in (await db.execute(select(Run).where(Run.id.in_(run_ids)))).scalars().all()
    }
    task_ids = {s["task_id"] for s in runs if s["task_id"]}
    tasks = {}
    if task_ids:
        tasks = {
            t.id: t
            for t in (
                await db.execute(
                    select(Task).where(Task.project_id == project_id, Task.id.in_(task_ids))
                )
            )
            .scalars()
            .all()
        }
    conversation_ids = {s["conversation_id"] for s in runs if s["conversation_id"]}
    conversation_ids |= {r.conversation_id for r in run_rows.values() if r.conversation_id}
    titles: Dict[str, Optional[str]] = {}
    origins: Dict[str, Optional[str]] = {}
    if conversation_ids:
        for conversation_id, title, origin in (
            await db.execute(
                select(Conversation.id, Conversation.title, Conversation.origin).where(
                    Conversation.project_id == project_id,
                    Conversation.id.in_(conversation_ids),
                )
            )
        ).all():
            titles[conversation_id] = title
            origins[conversation_id] = origin
    reviews = set(
        (
            await db.execute(
                select(InboundQueueEntry.delivered_in_run_id).where(
                    InboundQueueEntry.delivered_in_run_id.in_(run_ids),
                    InboundQueueEntry.review_task_id.isnot(None),
                )
            )
        )
        .scalars()
        .all()
    )
    tool_errors = await _tool_error_counts(db, run_ids)
    for summary in runs:
        run = run_rows.get(summary["run_id"])
        summary["tool_errors"] = tool_errors.get(summary["run_id"], 0)
        measured = usage.get(summary["run_id"])
        status = summary["run_status"] or (run.status if run else None)
        micros = measured.api_equivalent_usd_micros if measured else None
        summary["cost_state"] = _cost_state(status, measured, summary["ended"])
        summary["cost_usd"] = (
            micros / 1_000_000
            if micros is not None and summary["cost_state"] == "measured"
            else None
        )
        # The run's `spend` object (spend-units D4): its own unit and any estimate, once ended.
        summary["spend"] = spend_module.of_usages(
            [measured] if summary["cost_state"] != "running" else []
        )
        summary["model"] = (measured.model if measured and measured.model else None) or (
            summary.get("model") or None
        )
        task_id = summary["task_id"] or (run.task_id if run else None)
        summary["task_id"] = task_id
        task = tasks.get(task_id) if task_id else None
        summary["task_ref"] = task.readable_id if task else None
        summary["task_title"] = task.title if task else None
        summary["task_missing"] = bool(task_id and task is None)
        summary["conversation_id"] = summary["conversation_id"] or (
            run.conversation_id if run else None
        )
        summary["conversation_title"] = titles.get(summary["conversation_id"] or "")
        summary["run_kind"] = run_kind(
            origins.get(summary["conversation_id"] or ""),
            bool(task_id),
            summary["run_id"] in reviews,
        )


#: What a run was, as a profile's and a flow's run lists name it
#: (`profiles-threads-and-builds-everywhere` D5). `kind` on a trace row is already the trace's own
#: kind (a run, a worker call, a request), so a run's kind is its own field.
RUN_KINDS = ("thread", "task", "review", "mender", "job", "message")


def run_kind(origin: Optional[str], has_task: bool, reviewed: bool) -> str:
    """A run's kind, from its conversation's origin and whether it reviewed a task: a review, a
    mender's turn, a task build (any run bound to a task, a flow's firing on a task or a briefing
    on assignment included), a job's unbound firing, the operator's thread (a document's
    conversation is one), or a run a message started (a peer's, a handoff, a divergence's)."""
    if reviewed:
        return "review"
    if origin == "mender":
        return "mender"
    if has_task:
        return "task"
    if origin == "job":
        return "job"
    if origin in ("operator", "spec"):
        return "thread"
    return "message"


def _cursor_text(span: TraceSpan) -> str:
    return f"{span.start_time.isoformat()}|{span.span_id}"


def _roots(
    query: Any,
    project_id: str,
    run_ids: Optional[Iterable[str]],
    operation: Optional[str],
    since: Optional[datetime],
    until: Optional[datetime],
) -> Any:
    """*query* narrowed to the project's root spans that match the traces view's filters: the
    list and the totals read the same set, so the statistics are over exactly what is listed."""
    query = query.where(TraceSpan.project_id == project_id, TraceSpan.parent_span_id.is_(None))
    if operation:
        query = query.where(TraceSpan.operation == operation)
    if run_ids is not None:
        query = query.where(TraceSpan.run_id.in_(list(run_ids)))
    if since is not None:
        query = query.where(TraceSpan.start_time >= since)
    if until is not None:
        query = query.where(TraceSpan.start_time < until)
    return query


async def list_traces(
    db: AsyncSession,
    project_id: str,
    *,
    limit: int = 50,
    before: Optional[str] = None,
    run_ids: Optional[Iterable[str]] = None,
    operation: Optional[str] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
) -> Dict[str, Any]:
    """The project's traces, newest first, one page (keyset on the root's start); with
    *operation*, only the traces whose root is that operation (D8); with *since* / *until*, only
    those that started in [since, until). A run's row carries the fields the traces view lists."""
    query = _roots(select(TraceSpan), project_id, run_ids, operation, since, until)
    if before:
        stamp, _, span_id = before.partition("|")
        at = datetime.fromisoformat(stamp)
        query = query.where(
            or_(
                TraceSpan.start_time < at,
                and_(TraceSpan.start_time == at, TraceSpan.span_id < span_id),
            )
        )
    rows = (
        (
            await db.execute(
                query.order_by(TraceSpan.start_time.desc(), TraceSpan.span_id.desc()).limit(
                    limit + 1
                )
            )
        )
        .scalars()
        .all()
    )
    page = list(rows[:limit])
    counts: Dict[str, int] = {}
    if page:
        counts = dict(
            (
                await db.execute(
                    select(TraceSpan.trace_id, func.count())
                    .where(TraceSpan.trace_id.in_([row.trace_id for row in page]))
                    .group_by(TraceSpan.trace_id)
                )
            ).all()
        )
    summaries = [_summary(row, counts.get(row.trace_id, 1)) for row in page]
    await _describe_runs(db, project_id, summaries)
    return {
        "traces": summaries,
        "next_before": _cursor_text(page[-1]) if len(rows) > limit and page else None,
    }


#: Run ids bound per statement, under SQLite's variable limit.
_ID_CHUNK = 500

#: What the traces view groups by (FR-5).
GROUPINGS = ("agent", "model", "task", "conversation", "kind", "day")

#: The spans inside a run that time it waiting for a permission or an answer (FR-7).
_WAIT_OPERATIONS = ("aw.permission_wait", "aw.ask_user")

_KIND_LABELS = {
    "run": "Agent runs",
    "worker": "Worker calls",
    "request": "Requests",
    "work": "Background work",
    "event": "Events",
}


async def _tool_error_counts(db: AsyncSession, run_ids: List[str]) -> Dict[str, int]:
    """How many tool calls ended in error in each of *run_ids*: the tool spans whose status is
    `error` (a call whose result was an error, or that was interrupted)."""
    return dict(
        (
            await db.execute(
                select(TraceSpan.run_id, func.count())
                .where(
                    TraceSpan.run_id.in_(run_ids),
                    TraceSpan.operation == "execute_tool",
                    TraceSpan.status == "error",
                )
                .group_by(TraceSpan.run_id)
            )
        ).all()
    )


def _empty_totals() -> Dict[str, Any]:
    return {
        "count": 0,
        "errors": 0,
        "error_kinds": {"failed": 0, "stopped": 0, "trace_error": 0},
        "running": 0,
        "cost_usd_micros": None,
        "priced": 0,
        "unpriced": 0,
        "duration_seconds": 0.0,
        "duration_avg_seconds": None,
        "tokens": None,
        "model_calls": 0,
        "tool_calls": 0,
        "tool_errors": 0,
        "wait_seconds": 0.0,
        "_spend": spend_module.Spend(),
    }


def _add(totals: Dict[str, Any], item: Dict[str, Any]) -> None:
    totals["count"] += 1
    if item.get("usage") is not None and item["cost_state"] != "running":
        totals["_spend"].add_usage(item["usage"])
    if item["error_kind"]:
        totals["errors"] += 1
        totals["error_kinds"][item["error_kind"]] += 1
    if item["duration"] is None:
        totals["running"] += 1
    else:
        totals["duration_seconds"] += item["duration"]
    if item["cost_state"] == "measured":
        totals["cost_usd_micros"] = (totals["cost_usd_micros"] or 0) + item["micros"]
        totals["priced"] += 1
    elif item["cost_state"] == "unpriced":
        totals["unpriced"] += 1
    if item["tokens"] is not None:
        if totals["tokens"] is None:
            totals["tokens"] = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        for key, value in item["tokens"].items():
            totals["tokens"][key] += value
    totals["model_calls"] += item["model_calls"]
    totals["tool_calls"] += item["tool_calls"]
    totals["tool_errors"] += item["tool_errors"]
    totals["wait_seconds"] += item["wait"]


def _close(totals: Dict[str, Any]) -> Dict[str, Any]:
    totals["spend"] = totals.pop("_spend").view()
    timed = totals["count"] - totals["running"]
    totals["duration_avg_seconds"] = totals["duration_seconds"] / timed if timed else None
    return totals


def _seconds(start: Optional[datetime], end: Optional[datetime]) -> Optional[float]:
    if start is None or end is None:
        return None
    return max(0.0, (end - start).total_seconds())


async def trace_totals(
    db: AsyncSession,
    project_id: str,
    *,
    run_ids: Optional[Iterable[str]] = None,
    operation: Optional[str] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    group_by: Optional[str] = None,
    utc_offset_minutes: int = 0,
) -> Dict[str, Any]:
    """The traces view's statistics over every trace the filters match, not one page (FR-8), and,
    with *group_by*, the same statistics for each group (FR-5).

    Cost is the sum over the measured runs; a finished run the Hub could not measure is left out
    and counted as `unpriced`, and a run still going is neither (FR-14). Errors follow
    `_error_kind` (FR-6). Tokens, model and tool calls and waiting time are the secondary figures
    (FR-7). *utc_offset_minutes* is the operator's own offset, so a `day` is their calendar day."""
    if group_by is not None and group_by not in GROUPINGS:
        raise ValueError(f"cannot group by {group_by!r}; one of {', '.join(GROUPINGS)}")
    attributes = TraceSpan.attributes
    roots = (
        await db.execute(
            _roots(
                select(
                    TraceSpan.run_id,
                    TraceSpan.operation,
                    TraceSpan.status,
                    TraceSpan.start_time,
                    TraceSpan.end_time,
                    TraceSpan.ended,
                    attributes["gen_ai.agent.name"].as_string(),
                    attributes["gen_ai.request.model"].as_string(),
                    attributes["aw.task.id"].as_string(),
                    attributes["gen_ai.conversation.id"].as_string(),
                    attributes["aw.run.status"].as_string(),
                ),
                project_id,
                run_ids,
                operation,
                since,
                until,
            )
        )
    ).all()

    # What each matched run adds, read once per table. The ids come from the roots already read,
    # so no table re-runs the roots subquery (it matched tens of thousands of rows per table).
    matched = sorted({row[0] for row in roots if row[0]})
    usage: Dict[str, TurnUsage] = {}
    run_rows: Dict[str, Tuple[str, Optional[str]]] = {}
    calls: Dict[Tuple[str, str], int] = {}
    tool_errors: Dict[str, int] = {}
    waits: Dict[str, float] = {}
    for at in range(0, len(matched), _ID_CHUNK):
        ids = matched[at : at + _ID_CHUNK]
        for u in (
            (await db.execute(select(TurnUsage).where(TurnUsage.run_id.in_(ids)))).scalars().all()
        ):
            usage[u.run_id] = u
        for rid, status, task_id in (
            await db.execute(select(Run.id, Run.status, Run.task_id).where(Run.id.in_(ids)))
        ).all():
            run_rows[rid] = (status, task_id)
        for rid, op, count in (
            await db.execute(
                select(TraceSpan.run_id, TraceSpan.operation, func.count())
                .where(
                    TraceSpan.run_id.in_(ids),
                    TraceSpan.operation.in_(("chat", "execute_tool")),
                )
                .group_by(TraceSpan.run_id, TraceSpan.operation)
            )
        ).all():
            calls[(rid, op)] = count
        tool_errors.update(await _tool_error_counts(db, ids))
    if matched:
        # Waiting spans are rare: read them through the project/operation index, not per run.
        wanted = set(matched)
        for rid, start, end in (
            await db.execute(
                select(TraceSpan.run_id, TraceSpan.start_time, TraceSpan.end_time).where(
                    TraceSpan.project_id == project_id,
                    TraceSpan.operation.in_(_WAIT_OPERATIONS),
                    TraceSpan.run_id.is_not(None),
                )
            )
        ).all():
            if rid in wanted:
                waits[rid] = waits.get(rid, 0.0) + (_seconds(start, end) or 0.0)

    items: List[Dict[str, Any]] = []
    for run_id, op, status, start, end, ended, agent, model, task_id, conv, run_status in roots:
        item: Dict[str, Any] = {
            "kind": "run" if run_id else _KINDS.get(op, op),
            "agent": agent,
            "model": model or None,
            "task": task_id,
            "conversation": conv,
            "start": start,
            "duration": _seconds(start, end) if ended else None,
            "cost_state": None,
            "micros": 0,
            "tokens": None,
            "model_calls": 0,
            "tool_calls": 0,
            "tool_errors": 0,
            "wait": 0.0,
        }
        if run_id:
            run = run_rows.get(run_id)
            run_status = run_status or (run[0] if run else None)
            item["task"] = task_id or (run[1] if run else None)
            measured = usage.get(run_id)
            item["cost_state"] = _cost_state(run_status, measured, bool(ended))
            item["usage"] = measured
            if measured is not None:
                if item["cost_state"] == "measured":
                    item["micros"] = measured.api_equivalent_usd_micros
                item["model"] = measured.model or item["model"]
                if measured.input_tokens is not None or measured.output_tokens is not None:
                    item["tokens"] = {
                        "input": measured.input_tokens or 0,
                        "output": measured.output_tokens or 0,
                        "cache_read": measured.cache_read_tokens or 0,
                        "cache_write": measured.cache_write_tokens or 0,
                    }
            item["model_calls"] = calls.get((run_id, "chat"), 0)
            item["tool_calls"] = calls.get((run_id, "execute_tool"), 0)
            item["tool_errors"] = tool_errors.get(run_id, 0)
            item["wait"] = waits.get(run_id, 0.0)
        item["error_kind"] = _error_kind(status, run_status)
        items.append(item)

    overall = _empty_totals()
    for item in items:
        _add(overall, item)
    answer: Dict[str, Any] = {"totals": _close(overall), "group_by": group_by, "groups": None}
    if group_by is None:
        return answer

    offset = timedelta(minutes=utc_offset_minutes)
    buckets: Dict[str, Dict[str, Any]] = {}
    for item in items:
        if group_by == "day":
            key = (item["start"] + offset).date().isoformat()
        else:
            key = item[group_by] or ""
        bucket = buckets.setdefault(key, {"key": key, "totals": _empty_totals()})
        _add(bucket["totals"], item)
    groups = [{"key": b["key"], "totals": _close(b["totals"])} for b in buckets.values()]
    await _label_groups(db, project_id, group_by, groups)
    if group_by == "day":
        groups.sort(key=lambda g: g["key"], reverse=True)
    else:
        # The expensive and the busy first; a group with no measured cost after every priced one.
        groups.sort(
            key=lambda g: (
                -(
                    g["totals"]["cost_usd_micros"]
                    if g["totals"]["cost_usd_micros"] is not None
                    else -1
                ),
                -g["totals"]["count"],
                g["label"],
            )
        )
    answer["groups"] = groups
    return answer


async def _label_groups(
    db: AsyncSession, project_id: str, group_by: str, groups: List[Dict[str, Any]]
) -> None:
    """Give each group the words it is shown by: a task's reference and title (or that it no
    longer exists, never its raw id), a conversation's title, a kind's name."""
    keys = [g["key"] for g in groups if g["key"]]
    tasks: Dict[str, Task] = {}
    titles: Dict[str, Optional[str]] = {}
    if group_by == "task" and keys:
        tasks = {
            t.id: t
            for t in (
                await db.execute(
                    select(Task).where(Task.project_id == project_id, Task.id.in_(keys))
                )
            )
            .scalars()
            .all()
        }
    if group_by == "conversation" and keys:
        titles = dict(
            (
                await db.execute(
                    select(Conversation.id, Conversation.title).where(
                        Conversation.project_id == project_id, Conversation.id.in_(keys)
                    )
                )
            ).all()
        )
    for group in groups:
        key = group["key"]
        detail: Optional[str] = None
        missing = False
        if group_by == "task":
            task = tasks.get(key)
            if not key:
                label, detail = "No task", "Conversation turns, not a task"
            elif task is None:
                label, missing = "Task no longer exists", True
            else:
                label = task.readable_id or task.title or "Untitled task"
                detail = task.title if task.readable_id else None
        elif group_by == "conversation":
            label = (
                (titles.get(key) or "").strip() or "New conversation" if key else "No conversation"
            )
        elif group_by == "kind":
            label = _KIND_LABELS.get(key, key)
        else:
            label = key or {"agent": "No agent", "model": "No model"}.get(group_by, "")
        group.update({"label": label, "detail": detail, "missing": missing})


async def get_trace(
    db: AsyncSession, project_id: str, trace_id: str, *, offset: int = 0, limit: int = 500
) -> Optional[Dict[str, Any]]:
    root = (
        await db.execute(
            select(TraceSpan).where(
                TraceSpan.project_id == project_id,
                TraceSpan.trace_id == trace_id,
                TraceSpan.parent_span_id.is_(None),
            )
        )
    ).scalar_one_or_none()
    if root is None:
        return None
    total = (
        await db.execute(
            select(func.count())
            .select_from(TraceSpan)
            .where(TraceSpan.project_id == project_id, TraceSpan.trace_id == trace_id)
        )
    ).scalar_one()
    spans = (
        (
            await db.execute(
                select(TraceSpan)
                .where(TraceSpan.project_id == project_id, TraceSpan.trace_id == trace_id)
                .order_by(TraceSpan.start_time, TraceSpan.span_id)
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {
        "trace_id": trace_id,
        "kind": trace_kind(root),
        "run_id": root.run_id,
        "root": span_dict(root),
        "spans": [span_dict(span) for span in spans],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


async def trace_counts(db: AsyncSession, project_id: str) -> Dict[str, Any]:
    spans, traces, oldest = (
        await db.execute(
            select(
                func.count(),
                func.count(func.distinct(TraceSpan.trace_id)),
                func.min(TraceSpan.trace_started_at),
            ).where(TraceSpan.project_id == project_id)
        )
    ).one()
    if isinstance(oldest, str):  # an aggregate skips the column's type decorator
        oldest = datetime.fromisoformat(oldest)
    if oldest is not None and oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=timezone.utc)
    by_operation = dict(
        (
            await db.execute(
                select(TraceSpan.operation, func.count())
                .where(TraceSpan.project_id == project_id)
                .group_by(TraceSpan.operation)
            )
        ).all()
    )
    return {
        "span_count": spans,
        "trace_count": traces,
        "oldest_trace_at": oldest.isoformat() if oldest else None,
        "spans_by_operation": by_operation,
        "dropped_spans": dropped_spans(project_id),
    }


#: How often each project's spans are counted (`screens-stop-repeating-work-on-every-read`, FR-6).
COUNT_INTERVAL_SECONDS = 60.0

#: The latest count per project and when it finished; written only by `run_counts_refresher`.
_COUNTS: Dict[str, Tuple[Dict[str, Any], datetime]] = {}


def cached_trace_counts(project_id: str) -> Dict[str, Any]:
    """The latest background count of *project_id*'s spans, with `counts_at`; every count null
    (and `counts_at` null) before the first one finishes. Never touches the database."""
    cached = _COUNTS.get(project_id)
    if cached is None:
        return {
            "span_count": None,
            "trace_count": None,
            "oldest_trace_at": None,
            "spans_by_operation": None,
            "dropped_spans": dropped_spans(project_id),
            "counts_at": None,
        }
    counts, counted_at = cached
    return {
        **counts,
        "dropped_spans": dropped_spans(project_id),
        "counts_at": counted_at.isoformat(),
    }


async def refresh_trace_counts() -> None:
    """One counting pass over every project, a project at a time."""
    from .db.engine import async_session_factory

    async with async_session_factory() as db:
        project_ids = (await db.execute(select(Project.id))).scalars().all()
    for project_id in project_ids:
        counted_at = datetime.now(timezone.utc)  # the count reflects the table as of now
        try:
            async with async_session_factory() as db:
                counts = await trace_counts(db, project_id)
        except Exception:  # noqa: BLE001 -- the last count stays until the next pass
            logger.warning("counting the spans of %s failed", project_id, exc_info=True)
            continue
        _COUNTS[project_id] = (counts, counted_at)


async def run_counts_refresher() -> None:
    """Count every project's spans at most once a minute, off every request's path, until
    cancelled."""
    while True:
        started = asyncio.get_running_loop().time()
        try:
            await refresh_trace_counts()
        except Exception:  # noqa: BLE001 -- try again next pass
            logger.warning("counting trace spans failed", exc_info=True)
        spent = asyncio.get_running_loop().time() - started
        # A write just after a pass starts shows once the next pass ends: start-to-start plus one
        # pass. Shorten the wait by the pass time twice (plus a margin) to hold the 60 s bound.
        await asyncio.sleep(max(COUNT_INTERVAL_SECONDS - 2 * spent - 3.0, 1.0))


# --- export and clear (D3) --------------------------------------------------------------------


def parse_bound(value: Optional[str]) -> Optional[datetime]:
    """A date (`2026-10-19`, read as midnight UTC) or an ISO datetime, as an aware datetime."""
    if not value:
        return None
    text = value.strip()
    try:
        if len(text) == 10:
            return datetime.combine(date.fromisoformat(text), time.min, tzinfo=timezone.utc)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{value!r} is not a date (YYYY-MM-DD) or an ISO datetime") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _window(project_id: str, since: Optional[datetime], until: Optional[datetime]) -> List[Any]:
    clauses: List[Any] = [TraceSpan.project_id == project_id]
    if since is not None:
        clauses.append(TraceSpan.trace_started_at >= since)
    if until is not None:
        clauses.append(TraceSpan.trace_started_at < until)
    return clauses


async def clear_traces(
    db: AsyncSession, project_id: str, since: Optional[datetime], until: Optional[datetime]
) -> Dict[str, int]:
    """Delete every trace of the project that started in [since, until). Caller commits."""
    clauses = _window(project_id, since, until)
    traces = (
        await db.execute(select(func.count(func.distinct(TraceSpan.trace_id))).where(*clauses))
    ).scalar_one()
    result = await db.execute(delete(TraceSpan).where(*clauses))
    return {"deleted_spans": result.rowcount or 0, "deleted_traces": traces}


def _nanos(at: Optional[datetime]) -> str:
    if at is None:
        return "0"
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return str(int(at.timestamp()) * 1_000_000_000 + at.microsecond * 1000)


def _any_value(value: Any) -> Dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    if isinstance(value, (list, tuple)) and all(
        isinstance(item, (str, bool, int, float)) for item in value
    ):
        return {"arrayValue": {"values": [_any_value(item) for item in value]}}
    # Structured content (messages, tool arguments) travels as JSON text, which every OTLP backend
    # reads; the GenAI conventions allow it where structured attributes are unsupported.
    return {"stringValue": json.dumps(value, ensure_ascii=False, default=str)}


def _attributes(values: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        {"key": key, "value": _any_value(value)}
        for key, value in values.items()
        if value is not None
    ]


_OTLP_STATUS = {"unset": 0, "ok": 1, "error": 2}
#: SPAN_KIND_INTERNAL (1) for the Hub's own work, CLIENT (3) for a call out to a model.
_OTLP_KIND = {"chat": 3}


def otlp_span(span: TraceSpan) -> Dict[str, Any]:
    status: Dict[str, Any] = {"code": _OTLP_STATUS.get(span.status, 0)}
    if span.status_message and span.status == "error":
        status["message"] = span.status_message
    body: Dict[str, Any] = {
        "traceId": span.trace_id,
        "spanId": span.span_id,
        "name": span.name,
        "kind": _OTLP_KIND.get(span.operation, 1),
        "startTimeUnixNano": _nanos(span.start_time),
        "endTimeUnixNano": _nanos(span.end_time or span.start_time),
        "attributes": _attributes(span.attributes or {}),
        "events": [
            {
                "timeUnixNano": _nanos(
                    datetime.fromisoformat(event["time"]) if event.get("time") else None
                ),
                "name": event.get("name", "event"),
                "attributes": _attributes(event.get("attributes") or {}),
            }
            for event in (span.events or [])
        ],
        "status": status,
    }
    if span.parent_span_id:
        body["parentSpanId"] = span.parent_span_id
    retry_of = (span.attributes or {}).get("aw.run.retry_of") if not span.parent_span_id else None
    if retry_of:
        body["links"] = [
            {
                "traceId": trace_id_for_run(retry_of),
                "spanId": root_span_id(retry_of),
                "attributes": _attributes({"aw.link": "retry_of"}),
            }
        ]
    return body


def _resource(project_id: str) -> Dict[str, Any]:
    return {
        "attributes": _attributes(
            {
                "service.name": "agentweave-hub",
                "service.version": __version__,
                "aw.project.id": project_id,
            }
        )
    }


SCOPE = {"name": "agentweave.hub", "version": __version__}


def otlp_payload(project_id: str, spans: Sequence[TraceSpan]) -> Dict[str, Any]:
    """One OTLP/HTTP JSON `ExportTraceServiceRequest` for *spans* of one project."""
    return {
        "resourceSpans": [
            {
                "resource": _resource(project_id),
                "scopeSpans": [{"scope": SCOPE, "spans": [otlp_span(span) for span in spans]}],
            }
        ]
    }


def otlp_log_records(spans: Iterable[Any]) -> List[Dict[str, Any]]:
    """The `log` events of *spans* as OTLP log records, each naming its trace and span (D7).
    *spans* are rows, or anything carrying `trace_id`, `span_id` and `events`."""
    records = []
    for span in spans:
        for event in span.events or []:
            if event.get("name") != "log":
                continue
            attributes = dict(event.get("attributes") or {})
            stamp = _nanos(datetime.fromisoformat(event["time"]) if event.get("time") else None)
            records.append(
                {
                    "timeUnixNano": stamp,
                    "observedTimeUnixNano": stamp,
                    "severityNumber": attributes.pop("log.severity_number", 13),
                    "severityText": attributes.pop("log.severity", "WARNING"),
                    "body": {"stringValue": attributes.pop("log.body", "")},
                    "attributes": _attributes(attributes),
                    "traceId": span.trace_id,
                    "spanId": span.span_id,
                }
            )
    return records


def otlp_logs_payload(project_id: str, records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """One OTLP/HTTP JSON `ExportLogsServiceRequest` for *records* of one project."""
    return {
        "resourceLogs": [
            {
                "resource": _resource(project_id),
                "scopeLogs": [{"scope": SCOPE, "logRecords": list(records)}],
            }
        ]
    }


async def stream_export(
    session_factory: Any,
    project_id: str,
    since: Optional[datetime],
    until: Optional[datetime],
    page: int = 500,
) -> AsyncIterator[bytes]:
    """The export as OTLP JSON, produced a page at a time (keyset on trace start and span id), so a
    project kept forever is never held in memory whole: the spans as `resourceSpans`, then the
    Hub's log records on them as `resourceLogs` (D7), a second pass over the same window.
    One file holding both signals' requests side by side, each in its OTLP/HTTP JSON shape."""
    resource = json.dumps(_resource(project_id), ensure_ascii=False)
    scope = json.dumps(SCOPE, ensure_ascii=False)
    yield ('{"resourceSpans": [{"resource": ' + resource).encode("utf-8")
    yield (', "scopeSpans": [{"scope": ' + scope + ', "spans": [').encode("utf-8")
    first = True
    async for rows in _export_pages(session_factory, project_id, since, until, page):
        for span in rows:
            chunk = json.dumps(otlp_span(span), ensure_ascii=False)
            yield (chunk if first else "," + chunk).encode("utf-8")
            first = False
    yield b']}]}], "resourceLogs": [{"resource": '
    yield (resource + ', "scopeLogs": [{"scope": ' + scope + ', "logRecords": [').encode("utf-8")
    first = True
    async for rows in _export_pages(session_factory, project_id, since, until, page):
        for record in otlp_log_records(rows):
            chunk = json.dumps(record, ensure_ascii=False)
            yield (chunk if first else "," + chunk).encode("utf-8")
            first = False
    yield b"]}]}]}"


async def _export_pages(
    session_factory: Any,
    project_id: str,
    since: Optional[datetime],
    until: Optional[datetime],
    page: int,
) -> AsyncIterator[Sequence[TraceSpan]]:
    after: Optional[Tuple[datetime, str]] = None
    while True:
        async with session_factory() as db:
            query = select(TraceSpan).where(*_window(project_id, since, until))
            if after is not None:
                query = query.where(
                    or_(
                        TraceSpan.trace_started_at > after[0],
                        and_(
                            TraceSpan.trace_started_at == after[0],
                            TraceSpan.span_id > after[1],
                        ),
                    )
                )
            rows = (
                (
                    await db.execute(
                        query.order_by(TraceSpan.trace_started_at, TraceSpan.span_id).limit(page)
                    )
                )
                .scalars()
                .all()
            )
        yield rows
        if len(rows) < page:
            break
        after = (rows[-1].trace_started_at, rows[-1].span_id)
