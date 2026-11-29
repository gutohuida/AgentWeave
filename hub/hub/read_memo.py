"""One computation for a read nothing it depends on has changed since (`history-stays-bounded`
HSB-8, FR-11).

A screen's poll is 24 reads at once (`hub-responsiveness-under-agent-load`), and the same list
reads arrive several times in it: every open window and tab polls them. On the operator's
database each is tens of milliseconds of the event loop's time (`GET /tasks` and `GET /loops`
the most), so asking each of them three times kept a burst over its 600 ms budget. When nothing
they read has been written in between, the second and third answer can only be the first one
again, so they are given the first one instead of being worked out again: whole, as the bytes
that were sent (`PollReadMemoMiddleware`), so a repeat costs no routing, authentication or
serialisation either.

**What "written" means.** Every SQLAlchemy engine in the process reports its statements here. A
statement that changes rows moves its table's write generation when it executes, and again when
its transaction commits. A computation records the tables its own statements read (the context
it runs in carries the set), and its answer is reused only while every one of those tables is at
the generation it was at when the computation started; a write committed while it was being
computed therefore leaves it unused. So a retention pass deleting old test results, or an agent's
trace spans, leaves a task list it never read as it was, while a task moving does not.

Two kinds of write are not attributed to one table, and move every answer on instead: a
statement whose table cannot be read off it (DDL among them), and an `UPDATE` or `DELETE` of a
table a foreign key references, which can cascade into the tables that reference it.

A read that arrives while the same read is still being computed waits for that computation
only if nothing at all has been written since it started; it read no earlier than the last write
the waiter could have seen.

State that lives only in this process (a checkout being prepared, a check waiting for a slot) is
not a row, so no write reports it; every event the Hub announces to its screens moves every answer
on instead (`note_announcement`), which is also what makes the refetch an announcement prompts
compute afresh.

**What it does not see**, and why each is bounded:

- In-process state that changes without being announced.
- Time. Some fields are derived from the clock (a heartbeat gone stale, a build's window), so an
  answer is reused for at most `MEMO_TTL_SECONDS` however quiet the database is.
- A writer outside this process, or a read made through some other context. The Hub is its
  database's only writer; the TTL bounds anything else.

A failed computation is never shared: whoever was waiting on it computes for itself.
"""

from __future__ import annotations

import asyncio
import contextvars
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, FrozenSet, Hashable, Optional, Set

from sqlalchemy import event
from sqlalchemy.engine import Engine

#: How long an answer is reused while nothing it read is written: long enough to cover one poll
#: burst, short enough that a clock-derived field is never noticeably behind.
MEMO_TTL_SECONDS = 1.0

#: How many distinct reads are kept (one per project and query); the oldest is dropped past it.
MEMO_MAX_ENTRIES = 64

_WRITE = re.compile(
    r"^\s*(?:(INSERT|REPLACE)(?:\s+OR\s+\w+)?\s+INTO|(UPDATE)(?:\s+OR\s+\w+)?|(DELETE)\s+FROM)"
    r"\s+\"?(\w+)",
    re.IGNORECASE,
)
_WRITE_VERBS = ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER")
_WORDS = re.compile(r"\w+")
_CTE_WRITE = re.compile(r"\b(?:INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)
_WROTE_KEY = "aw_read_memo_wrote"
#: Stands for "every table": a write this module cannot attribute to one.
_EVERY = "*"
#: Announcements that do not move answers on (`note_announcement`).
_UNANNOUNCED = frozenset({"agent_output"})

#: Every write moves this on; an in-flight computation is shared only while it has not moved.
_generation = 0
_table_generations: Dict[str, int] = {}
_referenced: Optional[FrozenSet[str]] = None
_tables: Optional[FrozenSet[str]] = None
_reading: "contextvars.ContextVar[Optional[Set[str]]]" = contextvars.ContextVar(
    "aw_read_memo_reading", default=None
)


@dataclass
class _Entry:
    started_generation: int
    started_tables: Dict[str, int]
    expires: float
    future: asyncio.Future
    #: The tables the computation read, once it has finished; None while it runs.
    read: Optional[FrozenSet[str]] = None
    done: bool = field(default=False)


_entries: Dict[Hashable, _Entry] = {}


def generation() -> int:
    """The process's write generation: it moves on every write and every commit of one."""
    return _generation


def bump(table: str = _EVERY) -> None:
    """Record a write to *table* (every table by default), so no answer that read it is reused."""
    global _generation
    _generation += 1
    _table_generations[table] = _table_generations.get(table, 0) + 1


def note_announcement(event_type: str) -> None:
    """An event the Hub is about to send its screens (`sse.SSEManager.publish`).

    The screens refetch these reads when they are told something changed, and what changed is not
    always a row: a checkout being prepared, a check waiting for a slot, live only in this process.
    So every announcement moves every answer on, and a refetch it prompts always computes afresh.
    An agent's output line is the exception: it is announced as it is written, many a second while
    agents work, prompts no refetch of either read, and its row is a table write like any other."""
    if event_type not in _UNANNOUNCED:
        bump()


def clear() -> None:
    """Forget every kept answer."""
    _entries.clear()


def _referenced_tables() -> FrozenSet[str]:
    """The tables some foreign key references: a change to one of their rows can cascade."""
    global _referenced
    if _referenced is None:
        from .db.models import Base

        _referenced = frozenset(
            fk.column.table.name
            for table in Base.metadata.tables.values()
            for fk in table.foreign_keys
        )
    return _referenced


def read_tables(statement: str) -> Set[str]:
    """Every table *statement* names. Any word that is a table's name counts, wherever it stands
    (`FROM a, b`, a subquery, a column sharing a table's name): an extra table only makes an
    answer reused less often, where a missed one would make it reused when it must not be."""
    global _tables
    if _tables is None:
        from .db.models import Base

        _tables = frozenset(Base.metadata.tables)
    return {word for word in _WORDS.findall(statement.lower()) if word in _tables}


def written_table(statement: str) -> Optional[str]:
    """The table *statement* writes, `"*"` for a write not attributable to one, None for a read."""
    match = _WRITE.match(statement)
    if match is None:
        head = statement.lstrip()[:7].upper()
        if head.startswith(_WRITE_VERBS):
            return _EVERY
        # A common table expression ahead of a write: not attributed, so every table.
        if head.startswith("WITH") and _CTE_WRITE.search(statement):
            return _EVERY
        return None
    table = match.group(4).lower()
    # A replace deletes the row it conflicts with, so it can cascade as a delete does.
    may_cascade = match.group(2) or match.group(3) or "REPLACE" in match.group(0).upper()
    if may_cascade and table in _referenced_tables():
        return _EVERY
    return table


@event.listens_for(Engine, "after_cursor_execute")
def _note_statement(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    # Never raises, as `_take_written` says; a statement it cannot account for moves every
    # answer on.
    try:
        table = written_table(statement)
        if table is not None:
            bump(table)
            conn.info.setdefault(_WROTE_KEY, set()).add(table)
            return
        reading = _reading.get()
        if reading is not None:
            reading.update(read_tables(statement))
    except Exception:  # noqa: BLE001
        bump()


@event.listens_for(Engine, "commit")
def _note_commit(conn):  # noqa: ANN001
    for table in _take_written(conn):
        bump(table)


@event.listens_for(Engine, "rollback")
def _note_rollback(conn):  # noqa: ANN001
    _take_written(conn)


def _take_written(conn) -> Set[str]:  # noqa: ANN001
    """The tables *conn* wrote since its last commit or rollback, forgotten as they are read.

    Never raises: these run inside SQLAlchemy's own commit and rollback, and a connection that
    has been invalidated refuses even `info` -- raising there left a rolled-back session unable
    to close. Nothing is lost by it: every write already moved its table on as it ran."""
    try:
        return conn.info.pop(_WROTE_KEY, set())
    except Exception:  # noqa: BLE001
        return set()


def _still_current(entry: _Entry, now: float) -> bool:
    if now >= entry.expires:
        return False
    if not entry.done:
        return entry.started_generation == _generation
    assert entry.read is not None
    return all(
        _table_generations.get(table, 0) == entry.started_tables.get(table, 0)
        for table in (*entry.read, _EVERY)
    )


async def memoized(
    key: Hashable,
    compute: Callable[[], Awaitable[Any]],
    keep: Optional[Callable[[Any], bool]] = None,
) -> Any:
    """*compute*'s answer, or the answer a computation of the same *key* gave (or is giving)
    while nothing it read has been written, within `MEMO_TTL_SECONDS`.

    An answer *keep* refuses is this caller's alone: it is not kept, and whoever was waiting on it
    computes for itself, as for a failed computation. The answer is shared, not copied: callers
    must not mutate it.
    """
    now = time.monotonic()
    entry = _entries.get(key)
    if entry is not None and _still_current(entry, now):
        # Shielded: a waiter that is cancelled must not cancel the computation another owns.
        shared = await asyncio.shield(entry.future)
        if shared is not _FAILED:
            return shared
    mine = _Entry(
        started_generation=_generation,
        started_tables=dict(_table_generations),
        expires=now + MEMO_TTL_SECONDS,
        future=asyncio.get_running_loop().create_future(),
    )
    _entries.pop(key, None)
    _entries[key] = mine
    while len(_entries) > MEMO_MAX_ENTRIES:
        _entries.pop(next(iter(_entries)))
    read: Set[str] = set()
    token = _reading.set(read)
    try:
        answer = await compute()
    except BaseException:
        if _entries.get(key) is mine:
            _entries.pop(key, None)
        mine.future.set_result(_FAILED)
        raise
    finally:
        _reading.reset(token)
    if keep is not None and not keep(answer):
        if _entries.get(key) is mine:
            _entries.pop(key, None)
        mine.future.set_result(_FAILED)
        return answer
    mine.read = frozenset(read)
    mine.done = True
    mine.future.set_result(answer)
    return answer


class _Failed:
    """The answer a waiter is given when the computation it waited on did not finish."""


_FAILED = _Failed()


#: The reads a screen polls, the 24-request burst of `hub-responsiveness-under-agent-load`: each
#: list a screen asks for again whenever it is told something changed.
POLL_READS = re.compile(
    r"^/api/v1/projects/[^/]+/(?:agents|loops|conversations|accounting|tasks|questions"
    r"|agents/[^/]+/output|agent/[^/]+/conversations)/?$"
)

#: An answer larger than this is sent but not kept.
MEMO_MAX_BODY_BYTES = 4 * 1024 * 1024

#: What the authentication dependencies stamp on a request's scope (`auth.PROJECT_SCOPE_KEY`,
#: `auth.RUN_SCOPE_KEY`), named here so this module imports nothing of the Hub's at import time.
_PROJECT_SCOPE_KEY = "aw.project_id"
_RUN_SCOPE_KEY = "aw.run_id"


@dataclass
class _Answer:
    """One request's whole answer, as its ASGI messages, and what it stamped on its scope."""

    messages: list
    stamps: Dict[str, Any]
    keep: bool


class PollReadMemoMiddleware:
    """A poll read's whole answer, shared while nothing it read has been written (`memoized`).

    Answered whole, a repeated read costs neither its computation nor its serialisation, nor the
    routing, authentication and session of the layers inside this one. An answer is the same
    request's only: the key is the path, the query and the credential the request carried, and
    the credential's own lookup is among what the answer read, so revoking it moves the answer on.

    It is the innermost of the Hub's own layers (`main.create_app` adds it first) and keeps only
    what the route sent: a header a layer outside writes per request, CORS's answer to the
    caller's Origin among them, is written afresh for each caller on a copy of the kept message.

    Only an operator's successful answer is kept. A run's request, any status but 200 and an
    answer over `MEMO_MAX_BODY_BYTES` are sent as they came and never shared.
    """

    def __init__(self, app) -> None:  # noqa: ANN001
        self.app = app

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if (
            scope.get("type") != "http"
            or scope.get("method") != "GET"
            or not POLL_READS.match(scope.get("path", ""))
        ):
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        key = (
            "poll",
            scope.get("path"),
            scope.get("query_string", b""),
            headers.get(b"authorization"),
            headers.get(b"cookie"),
        )
        answer = await memoized(key, lambda: self._answer(scope, receive), keep=_kept)
        scope.update(answer.stamps)
        for message in answer.messages:
            # A copy, headers and all: the layers outside write their own headers onto the message
            # they are sent (CORS appends each caller's origin in place), and the kept one must
            # stay as the route sent it for the next caller.
            await send(_copied(message))

    async def _answer(self, scope, receive) -> _Answer:  # noqa: ANN001
        messages: list = []

        async def capture(message) -> None:  # noqa: ANN001
            messages.append(message)

        await self.app(scope, receive, capture)
        stamps = {k: scope[k] for k in (_PROJECT_SCOPE_KEY, _RUN_SCOPE_KEY) if k in scope}
        start = messages[0] if messages else {}
        size = sum(
            len(m.get("body", b"")) for m in messages if m.get("type") == "http.response.body"
        )
        keep = (
            start.get("type") == "http.response.start"
            and start.get("status") == 200
            and stamps.get(_RUN_SCOPE_KEY) is None
            and size <= MEMO_MAX_BODY_BYTES
        )
        return _Answer(messages=messages, stamps=stamps, keep=keep)


def _kept(answer: _Answer) -> bool:
    return answer.keep


def _copied(message: dict) -> dict:
    copy = dict(message)
    if "headers" in copy:
        copy["headers"] = list(copy["headers"])
    return copy
