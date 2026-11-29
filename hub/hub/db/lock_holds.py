"""A log line for every transaction that holds SQLite's write lock for more than a second.

Why it exists: on :8000 on 2026-11-29 a run's end could not be recorded because the database was
locked, and its task was held for two hours (F1215, vault `src-0549b97d8132`). Nothing recorded
which write held the lock at 12:15, so the cause could only be guessed. Every other writer waits
out a hold (`SQLITE_BUSY_TIMEOUT_SECONDS`), so a hold of a second is a second of every writer's
time; this names the code that held it, so the next one is a measurement rather than a guess.

What is measured: SQLite takes a transaction's write lock when its first write statement runs,
and releases it when the transaction commits or rolls back. The hold runs from the end of that
first write (any wait for the lock is the writer's wait, not its hold) to the end of the commit or
rollback, so the commit's own sync and any WAL checkpoint it runs are inside it. It is timed on
the connection, and named twice in the Hub's own frames: by the code that took the lock (its first
write) and the code that ended it. Each first write records its stack as raw tuples, a few
microseconds; they are turned into names only for a hold over the threshold.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from types import FrameType
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import event
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

#: A write-lock hold at least this long is logged, with the code that held it.
SLOW_LOCK_HOLD_SECONDS = 1.0

_READ_WORDS = frozenset({"SELECT", "PRAGMA", "BEGIN", "SAVEPOINT", "RELEASE", "EXPLAIN", "WITH"})
_HUB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_THIS_FILE = os.path.abspath(__file__)


#: A stack as raw `(file, function, line)` tuples, innermost first: cheap to take on every
#: transaction, and turned into names only for a hold that is logged.
_RawStack = List[Tuple[str, str, int]]
_STACK_DEPTH = 80


class _Hold:
    __slots__ = ("started", "statement", "writes", "taken_at")

    def __init__(self, started: float, statement: str, taken_at: _RawStack) -> None:
        self.started = started
        self.statement = statement
        self.writes = 1
        self.taken_at = taken_at


# Keyed by the driver connection's id, which both the cursor events and the dialect's commit can
# reach (the aiosqlite adapter takes no weak reference). An entry leaves when its transaction ends,
# and in any case when the pool takes the connection back or closes it, so an id is never reused
# while its entry is still here.
_holds: Dict[int, _Hold] = {}


def _key(connection: Any) -> int:
    return id(getattr(connection, "dbapi_connection", None) or connection)


def _is_write(statement: str) -> bool:
    words = statement.lstrip().split(None, 1)
    return bool(words) and words[0].upper() not in _READ_WORDS


def _first_line(statement: str) -> str:
    return " ".join(statement.split())[:120]


def _raw(frame: Optional[FrameType], into: _RawStack) -> None:
    while frame is not None and len(into) < _STACK_DEPTH:
        code = frame.f_code
        into.append((code.co_filename, code.co_name, frame.f_lineno))
        frame = frame.f_back


def _stack() -> _RawStack:
    """The current stack, the Hub's sync side first, then the async call stack behind it.

    SQLAlchemy's asyncio layer runs the driver's sync calls in a child greenlet, and the coroutine
    that awaited them is suspended in the parent greenlet while they run, so the parent's frame
    chain is the async call stack (a running coroutine's `cr_await` is empty, so the task's
    coroutine chain cannot be walked instead).
    """
    frames: _RawStack = []
    _raw(sys._getframe(2), frames)
    try:
        import greenlet

        parent = greenlet.getcurrent().parent
        if parent is not None:
            _raw(parent.gr_frame, frames)
    except Exception:  # noqa: BLE001 -- a log line's origin must not fail a write
        pass
    return frames


def _named(stack: _RawStack) -> str:
    """*stack*'s frames in the Hub's own files, as `module:function:line`, innermost first."""
    names: List[str] = []
    for filename, function, line in stack:
        if filename.startswith("<"):  # `<string>`, `<frozen runpy>`: no file to name
            continue
        path = os.path.abspath(filename)
        if path.startswith(_HUB_DIR) and path != _THIS_FILE:
            names.append(
                f"{os.path.relpath(path, _HUB_DIR).replace(os.sep, '/')}:{function}:{line}"
            )
            if len(names) == 8:
                break
    if names:
        return " <- ".join(names)
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return f"no Hub frame (task {task.get_name()})" if task is not None else "no Hub frame"


def _end(connection: Any, how: str) -> None:
    hold = _holds.pop(_key(connection), None)
    if hold is None:
        return
    held = time.monotonic() - hold.started
    if held < SLOW_LOCK_HOLD_SECONDS:
        return
    # Both ends: the first write names the code that took the lock, and the end names what let it
    # go, which for a session closed without committing is the pool's reset in a task of
    # SQLAlchemy's own (`AsyncSession.__aexit__` closes in a shielded task), naming nobody.
    logger.warning(
        "Slow database write: held the write lock %.2fs (%d write(s), ended by %s). "
        "Taken by %s; first write: %s. Ended by %s",
        held,
        hold.writes,
        how,
        _named(hold.taken_at),
        hold.statement,
        _named(_stack()),
    )


def _after_cursor_execute(
    conn, cursor, statement, parameters, context, executemany
):  # noqa: ANN001
    if not _is_write(statement):
        return
    key = _key(conn.connection)
    hold = _holds.get(key)
    if hold is None:
        _holds[key] = _Hold(time.monotonic(), _first_line(statement), _stack())
    else:
        hold.writes += 1


def _forget(dbapi_connection, connection_record):  # noqa: ANN001
    # A connection returned or closed without its transaction ending through the dialect
    # (invalidated, or reset by the pool's own rollback) holds nothing any more.
    _holds.pop(id(dbapi_connection), None)


def install(sync_engine: Engine) -> None:
    """Time every write transaction on *sync_engine*. No-op for other databases, and idempotent."""
    if sync_engine.dialect.name != "sqlite":
        return
    if event.contains(sync_engine, "after_cursor_execute", _after_cursor_execute):
        return
    event.listen(sync_engine, "after_cursor_execute", _after_cursor_execute)
    event.listen(sync_engine.pool, "checkin", _forget)
    event.listen(sync_engine.pool, "close", _forget)
    dialect = sync_engine.dialect
    commit, rollback = dialect.do_commit, dialect.do_rollback

    def do_commit(dbapi_connection):  # noqa: ANN001, ANN202
        try:
            commit(dbapi_connection)
        finally:
            _end(dbapi_connection, "commit")

    def do_rollback(dbapi_connection):  # noqa: ANN001, ANN202
        try:
            rollback(dbapi_connection)
        finally:
            _end(dbapi_connection, "rollback")

    dialect.do_commit = do_commit  # type: ignore[method-assign]
    dialect.do_rollback = do_rollback  # type: ignore[method-assign]
