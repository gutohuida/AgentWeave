"""SSE fan-out manager.

One SSEManager instance is shared across all requests.
Agents subscribe by calling .subscribe(project_id), which returns a queue.
After every write operation, call .broadcast(project_id, event_type, data).

The queue carries `sse_starlette.ServerSentEvent` objects (not pre-formatted
SSE wire strings). The /api/v1/events generator passes them straight to
`EventSourceResponse`, which encodes them with the correct `event:` and
`data:` lines.

Why not push a pre-formatted `"event: foo\\ndata: bar\\n\\n"` string?
sse_starlette treats any yielded string as the *data payload* of a
single-field ServerSentEvent and re-wraps it in another `data:` line.
The client then sees a doubled wire format
(`data: data: bar`) with no `event:` line, so the browser-side
EventSource / custom fetch() parser either ignores the event
(dispatches as the default `message` type) or surfaces the raw wire
format string as the payload. Pushing ServerSentEvent objects fixes
this once and for all.
"""

import asyncio
import contextlib
import logging
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, List

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sse_starlette.event import JSONServerSentEvent, ServerSentEvent

from . import read_memo, task_stage_push
from .operator_notices import NOTICE_EVENT, notice_for

logger = logging.getLogger(__name__)

_PENDING_KEY = "aw_pending_broadcasts"


class SubscriberQueue(asyncio.Queue):
    """A subscriber's queue, counting the events `publish` dropped because it was full.

    Still an `asyncio.Queue`, so callers that `get_nowait()` are unchanged. `stream_frames` reads
    and resets `dropped`, and tells the client (F253).
    """

    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize=maxsize)
        self.dropped = 0


class SSEManager:
    def __init__(self) -> None:
        # project_id -> list of asyncio.Queue
        self._subscribers: Dict[str, List[SubscriberQueue]] = {}
        # one instance-level operator stream, fed by every project's broadcasts
        self._operator_subscribers: List[SubscriberQueue] = []

    def subscribe(self, project_id: str) -> SubscriberQueue:
        """Register a new SSE subscriber for a project. Returns the queue.

        The queue carries `sse_starlette.ServerSentEvent` (or subclass)
        instances, NOT pre-formatted SSE wire strings. See module docstring.
        """
        q = SubscriberQueue(maxsize=256)
        self._subscribers.setdefault(project_id, []).append(q)
        return q

    def unsubscribe(self, project_id: str, queue: SubscriberQueue) -> None:
        """Remove a subscriber queue (called on client disconnect)."""
        subscribers = self._subscribers.get(project_id, [])
        with contextlib.suppress(ValueError):
            subscribers.remove(queue)
        if not subscribers:
            self._subscribers.pop(project_id, None)

    def subscribe_operator(self) -> SubscriberQueue:
        """Register a new subscriber for the one instance-level operator stream.

        Every project's broadcast also fans out here, envelope-stamped with
        that project's ID, so one connection sees every project's events —
        including a project with no open tab and no `subscribe(project_id)`
        listener of its own.
        """
        q = SubscriberQueue(maxsize=256)
        self._operator_subscribers.append(q)
        return q

    def unsubscribe_operator(self, queue: SubscriberQueue) -> None:
        with contextlib.suppress(ValueError):
            self._operator_subscribers.remove(queue)

    def has_listeners(self, project_id: str) -> bool:
        """Whether any open stream would receive *project_id*'s events."""
        return bool(self._subscribers.get(project_id) or self._operator_subscribers)

    async def broadcast(self, project_id: str, event_type: str, data: Any) -> None:
        """Push an SSE event now. See `publish`."""
        self.publish(project_id, event_type, data)

    def publish(self, project_id: str, event_type: str, data: Any) -> None:
        """Push an SSE event to all subscribers of a project, plus the one
        operator stream with `project_id` stamped into the envelope.

        Builds a JSONServerSentEvent with the event name and JSON-serialized
        payload. The events endpoint yields this directly to
        EventSourceResponse, which produces the correct wire format:
            event: <event_type>\\r\\n
            data: <json>\\r\\n
            \\r\\n

        The operator envelope's `project_id` always comes from this method's
        own argument, never from `data` — a caller-supplied `project_id` key
        in `data` is overwritten, not trusted.
        """
        read_memo.note_announcement(event_type)
        event = JSONServerSentEvent(data=data, event=event_type)
        for q in list(self._subscribers.get(project_id, [])):
            # Slow consumer — drop event rather than block. Kept as try/except
            # rather than contextlib.suppress: this runs per-subscriber on every
            # broadcast, and suppress() allocates a context manager each pass.
            try:  # noqa: SIM105
                q.put_nowait(event)
            except asyncio.QueueFull:
                q.dropped += 1

        if self._operator_subscribers:
            stamped_data = {**data, "project_id": project_id}
            operator_event = JSONServerSentEvent(data=stamped_data, event=event_type)
            for q in list(self._operator_subscribers):
                try:  # noqa: SIM105
                    q.put_nowait(operator_event)
                except asyncio.QueueFull:
                    q.dropped += 1

        # An event naming a task (or its run) pushes that task's stage to the open pages
        # (`task_stage_push`). Never raises into a writer.
        try:
            task_stage_push.note_event(project_id, event_type, data)
        except Exception:
            logger.exception("task stage push for %s failed", event_type)

        # The one seam every event passes: an event that calls the operator publishes its notice
        # here, once, after the event itself (`operator_notices`, D1). Never raises into a writer.
        try:
            notice = notice_for(project_id, event_type, data)
        except Exception:
            logger.exception("operator notice for %s failed", event_type)
            notice = None
        if notice is not None:
            self.publish(project_id, NOTICE_EVENT, notice)


def defer_broadcast(session: AsyncSession, project_id: str, event_type: str, data: Any) -> None:
    """Announce an event once `session`'s root transaction commits, and never if it does not.

    For a function that stages an event row with `persist_event(..., commit=False)` and leaves the
    commit to its caller: broadcasting at staging time announces a write a rollback can still take
    back (F335). The frame goes out from the `after_commit` listener below, in staging order.

    **Stage this before the commit that makes the write durable.** A deferred announcement is
    published only by a later root commit of the same session. If no commit follows — the caller
    already committed, then called the helper — the session's close clears the list and the frame
    is silently never sent, with no error and no log. So every caller's tests spy on
    `SSEManager.publish` and assert the frame arrives.
    """
    sync = session.sync_session
    if not sync.in_transaction():
        # Tie the list to a transaction, so a close without one ever running still clears it.
        sync.begin()
    sync.info.setdefault(_PENDING_KEY, []).append((project_id, event_type, data))


@event.listens_for(Session, "after_commit")
def _publish_deferred(session: Session) -> None:
    if session.in_nested_transaction():
        return
    for project_id, event_type, data in session.info.pop(_PENDING_KEY, []):
        try:
            sse_manager.publish(project_id, event_type, data)
        except Exception:
            # The commit has landed; raising here would answer 500 for a write that happened.
            logger.exception("deferred SSE broadcast %s failed", event_type)


@event.listens_for(Session, "after_transaction_end")
def _drop_deferred(session: Session, transaction) -> None:
    if transaction.parent is None:
        session.info.pop(_PENDING_KEY, None)


# Helper so the /api/v1/events generator can produce the "connected" frame
# as a proper ServerSentEvent without re-importing sse_starlette.
def make_connected_event() -> ServerSentEvent:
    """ServerSentEvent sent as the first frame on every SSE connection.

    Replaces the previous hand-crafted `"data: connected\\n\\n"` string
    (which sse_starlette was double-wrapping as `data: data: connected`).
    """
    return ServerSentEvent(data="connected", event="connected")


def make_gap_event(dropped: int) -> JSONServerSentEvent:
    """The frame that tells a client its queue overflowed and `dropped` events never reached it.

    Carries no `project_id`: a gap is stream metadata, like `connected`, and the operator queue's
    count mixes every project.
    """
    return JSONServerSentEvent(data={"dropped": dropped, "severity": "warn"}, event="stream_gap")


async def stream_frames(
    queue: SubscriberQueue, is_disconnected: Callable[[], Awaitable[bool]]
) -> AsyncGenerator:
    """The frames of one SSE connection: `connected`, then the queue's events, and a gap frame.

    After each yielded message, if `publish` dropped events meanwhile, the count is taken and reset
    and `stream_gap` goes out next. Drops only happen while the queue is full, so a full queue
    means messages are still to send and the check always runs -- a burst followed by silence
    cannot lose the gap. Callers keep their own `try/finally` unsubscribe.
    """
    yield make_connected_event()
    while True:
        if await is_disconnected():
            break
        # Block forever: EventSourceResponse produces keepalives via `ping`.
        yield await queue.get()
        if queue.dropped:
            count, queue.dropped = queue.dropped, 0
            yield make_gap_event(count)


sse_manager = SSEManager()
