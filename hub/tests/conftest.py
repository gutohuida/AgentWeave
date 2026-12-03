"""Shared test fixtures for AgentWeave Hub."""

import asyncio
import atexit
import collections
import contextlib
import logging
import os
import shutil
import sys
import tempfile
import warnings
import weakref
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

# Use a FILE-BACKED SQLite database for tests, in a directory this process makes and owns.
#
# It was `:memory:` until 2026-09-04, and that is what F285 was: SQLAlchemy's aiosqlite
# dialect picks the pool from the URL, and an in-memory URL gets a **StaticPool**, which
# hands *the same DBAPI connection* to every checkout with no in-use tracking. So every
# AsyncSession in the suite — a background run task's, and every HTTP request's
# `get_session` dependency — shared one connection and therefore one transaction, and
# returning a connection to the pool resets it, which means ROLLBACK. An HTTP request
# finishing was a rollback issued on the transaction a background task had open. Three
# tests failed on it in every CI run from 2026-09-03 to 2026-09-04, and the same defect
# made every concurrent-path test in the suite non-deterministic rather than just those.
#
# A file URL gets an `AsyncAdaptedQueuePool` — one connection per session, which is what
# production has always used (`hub/hub/config.py` defaults to a file and native mode sets
# DATABASE_URL to one). The two rejected alternatives were measured, not reasoned:
# `NullPool` on `:memory:` gives every session its own *empty* database, and a
# shared-cache memory URI is destroyed when its last connection closes. Both fail with
# `no such table`.
#
# The directory is per-process and removed at the end of the session, so concurrent runs
# cannot collide and a developer's TEMP does not accumulate a database per run. The
# `atexit` registration is only a backstop for a process that dies before
# `pytest_sessionfinish`; the ordered teardown that actually works is at the bottom of
# this file, because on Windows the directory cannot be removed until the engine has let
# go of the file.
_TEST_DB_DIR = tempfile.mkdtemp(prefix="aw-hub-tests-")
atexit.register(shutil.rmtree, _TEST_DB_DIR, True)
TEST_DATABASE_URL = f"sqlite+aiosqlite:///{(Path(_TEST_DB_DIR) / 'hub-test.db').as_posix()}"

# These are assignments, not `setdefault`. An inherited DATABASE_URL used to win here,
# and the `app` fixture below drops every table before each test — so running this suite
# from any shell that had one exported destroyed that database and still exited green.
# That is not a hypothetical shell: `_hub_native_start` (src/agentweave/cli.py) exports
# DATABASE_URL into the Hub's own environment, spawned agents inherited it, and this
# repository's instructions tell an agent to run `pytest hub/tests/`. So the environment
# most likely to run the suite was the one pointed at live operator data.

_inherited_database_url = os.environ.get("DATABASE_URL")
if _inherited_database_url and _inherited_database_url != TEST_DATABASE_URL:
    warnings.warn(
        f"Ignoring inherited DATABASE_URL={_inherited_database_url!r}. The Hub suite "
        f"always runs on {TEST_DATABASE_URL} because its fixtures drop every table.",
        stacklevel=1,
    )

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["AW_BOOTSTRAP_API_KEY"] = TEST_API_KEY = "aw_live_testkey_abcdefgh"

# The same environment carries the run's own authority, and that one is not overwritten but removed
# (F493). `trigger_agent` gives every run its bound credential and the Hub's address, and an agent
# running this suite inside its run handed both to every test: a test reaching a reporting path
# (`mcp_server._report_decision` under a fake operator answer) posted a decision that never happened
# to the live Hub, against the real run. The operator credentials are here for the same reason: no
# test acts on a real Hub. `test_suite_carries_no_run_credentials.py` keeps this list in step with
# what `trigger_agent` writes.
RUN_ENVIRONMENT_NAMES = (
    "AW_RUN_TOKEN",
    "AW_RUN_ID",
    "AW_AGENT_IDENTITY",
    "AW_WORKSPACE_DIR",
    "AW_PERMISSION_POSTURE",
    "AW_DECISION_TIMEOUT",
    "AW_QUESTION_TIMEOUT",
    "AW_TURN_DEPTH",
    "AW_CAN_ADMIN_SPECS",
    "HUB_URL",
    "HUB_API_KEY",
    "HUB_PROJECT_ID",
)
for _name in RUN_ENVIRONMENT_NAMES:
    os.environ.pop(_name, None)

# The project nearly every test addresses. It used to arrive as a side effect of
# `init_db`, which created a project when AW_BOOTSTRAP_PROJECT_ID was set — the same
# mechanism that put a "Default Project" in front of operators who had an older .env.
# Startup now creates no project at all, so the suite makes its own.
TEST_PROJECT_ID = "proj-test"
TEST_PROJECT_NAME = "Test Project"

import sqlalchemy as sa  # noqa: E402
from sqlalchemy import event, select  # noqa: E402

from hub.db.engine import async_session_factory, engine, init_db  # noqa: E402
from hub.db.models import Agent, ApiKey, Base, Project  # noqa: E402
from hub.main import create_app  # noqa: E402 — env must be set first
from hub.project_workspace import (  # noqa: E402
    # A module-level constant holding the unpatched original, not a function alias.
    resolve_project_workspace as _REAL_RESOLVE_PROJECT_WORKSPACE,  # noqa: N812
)


@event.listens_for(engine.sync_engine, "connect")
def _test_only_sqlite_pragmas(dbapi_connection, connection_record):  # noqa: ANN001
    """Trade durability this database will never need for the speed of the one it replaced.

    Moving off `:memory:` to fix F285 put every `drop_all` + `create_all` — roughly 90
    tables, once per test, for 1,500+ tests — onto the filesystem, and measured on this
    machine that was about 2.5x the whole suite's wall clock. Almost all of it is fsync:
    SQLite defaults to `synchronous=FULL` and a rollback journal written to disk, both of
    which exist to survive power loss.

    This database is deleted when the process exits. It has nothing to survive for, so
    the syncs stop. What is *not* traded away is the thing the move was for: each session
    still gets its own connection from a real pool, which is what F285 was about. These
    pragmas are per-connection and set only here, in the suite — production keeps
    SQLite's defaults.

    WAL rather than the faster `journal_mode=MEMORY`, deliberately. Under a rollback
    journal a writer holds an exclusive lock across its commit and readers block on it,
    so the sessions this change exists to let run concurrently would contend for the file
    and some would surface `database is locked` after the busy timeout (30s here, raised
    from SQLite's 5s default because a schema reset waits on whatever a previous test left
    open). Trading F285's
    shared-connection rollback for a fresh `SQLITE_BUSY` flake class would be no fix at
    all. WAL lets readers proceed against the last committed snapshot while one writer
    appends, which is the concurrency the suite actually exercises.
    """
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA synchronous=OFF")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


#: The file every *new* connection opens. `TEST_DATABASE_URL` names the first; the `app` fixture
#: moves this to a fresh file in the same directory for every test (F292, below).
_current_test_db_file = str(Path(_TEST_DB_DIR) / "hub-test.db")
_test_db_generation = 0


@event.listens_for(engine.sync_engine, "do_connect")
def _test_only_current_database_file(dialect, connection_record, cargs, cparams):  # noqa: ANN001
    """Open whichever file the current test owns, not the one the engine was built with.

    F292 (B): on CI, 1 run in 4-5 errored at the *setup* of a test with `database is locked` on
    the schema reset's `BEGIN IMMEDIATE`, and the ledger measured the holder as present before
    the reset begins: a connection holding an uncommitted write that `dispose()` cannot reach,
    because it is checked out by (or orphaned from) a previous test's task. Nine instruments never
    named that task. This does not need to: each test gets its own database file, so whatever a
    previous test left holding the old file is holding a file nobody reads again. The engine keeps
    its URL — every guard reading `engine.url` still sees `_TEST_DB_DIR` — and only the path a new
    connection opens changes, which is why the switch happens right after the pool is emptied.
    """
    del dialect, connection_record, cparams
    cargs[0] = _current_test_db_file


def _move_to_a_fresh_database_file() -> None:
    """Point new connections at a new file, and delete the previous test's file if nobody holds it.

    Deletion is best-effort and is what keeps a 4,000-test run from leaving 4,000 databases (and
    their WAL files) in TEMP. On Linux an unlink succeeds even while a leaked connection holds the
    file, which simply keeps its now-nameless inode; on Windows it fails, the file stays, and the
    whole directory goes at `pytest_sessionfinish`.
    """
    global _current_test_db_file, _test_db_generation
    previous = _current_test_db_file
    _test_db_generation += 1
    _current_test_db_file = str(Path(_TEST_DB_DIR) / f"hub-test-{_test_db_generation}.db")
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(OSError):
            os.remove(previous + suffix)
    shutil.copyfile(_schema_template(), _current_test_db_file)


_schema_template_file: "str | None" = None


def _schema_template() -> str:
    """A database file holding the models' schema and nothing else, built once per process.

    Every test used to build the schema itself (`drop_all` + `create_all`, under `BEGIN
    IMMEDIATE`) on the fresh file it had just been moved to. Measured 2026-10-24: about 240 ms a
    test, against a few ms to copy this file, which over ~8,900 tests was more than half of CI's
    Hub-suite wall clock. The schema still comes from `create_all` on the current models, as it
    always has; it is only built once instead of once per test. A plain synchronous engine in the
    default rollback-journal mode, so the result is one self-contained file: the per-connection
    pragmas above (WAL included) apply to each test's copy when the suite opens it.
    """
    global _schema_template_file
    if _schema_template_file is None:
        path = str(Path(_TEST_DB_DIR) / "schema-template.db")
        builder = sa.create_engine(f"sqlite:///{Path(path).as_posix()}")
        try:
            Base.metadata.create_all(builder)
        finally:
            builder.dispose()
        _schema_template_file = path
    return _schema_template_file


# The real engine, bound once. `test_suite_database_isolation.py` monkeypatches this module's
# `engine` name with a stand-in to exercise the guard without binding to a file, and the teardown
# fixture below must dispose the actual engine rather than whatever the name points at mid-test.
# Same convention, and same reason, as `_REAL_RESOLVE_PROJECT_WORKSPACE` above.
_REAL_ENGINE = engine

#: How many cancel-and-gather passes the teardown below will make before it gives up. Three is the
#: product's own bound (`inbound_queue.DELIVERY_ATTEMPT_LIMIT`) on how long a failing entry can keep
#: re-scheduling its agent; the rest is headroom for several agents chaining at once.
_MAX_BACKGROUND_SETTLE_PASSES = 10


# ---------------------------------------------------------------------------
# F292 diagnostic - name the connection that holds the file at the schema reset.
#
# DIAGNOSTIC ONLY. Nothing below changes what any fixture *does*; it records who
# checked out each pooled connection and prints that record only when the schema
# reset actually fails. A green run is as quiet as it was before.
#
# Why the obvious diagnostic is not enough. F292 asked for "the pool's checked-out
# count immediately before the `drop_all`", and that number is *structurally blind*
# to the leak it is looking for - measured 2026-09-05, not reasoned:
# `AsyncEngine.dispose()` does not merely empty the pool, it **replaces** it, and the
# fresh pool's counters start at zero while a connection checked out from the old
# pool is still open and still holding the file. So a leaked writer is invisible to
# `pool.checkedout()` at exactly the line that wants to see it. Hence a registry of
# our own, fed by engine-level `checkout`/`checkin` events, which survive the
# replacement (SQLAlchemy re-applies engine-level pool listeners to the new pool, and
# the old pool keeps its own - so a connection checked out before the dispose still
# dispatches its checkin afterwards; both halves measured).
#
# What the registry answers that the count cannot: *which test* checked the surviving
# connection out. The failure lands at the setup of the next test, which is never the
# one that caused it - all three CI failures recorded in F292 blame a victim.
_CHECKED_OUT: "dict[int, tuple[str, tuple[str, ...], weakref.ref]]" = {}

#: The nodeid of the test currently running, stamped onto every checkout. Set from
#: `pytest_runtest_logstart` rather than from a fixture, so that fixture ordering
#: cannot mis-attribute a checkout made during setup.
_CURRENT_TEST = "<no test running>"

#: Frames from outside this repository are noise in a checkout origin.
_REPO_MARKER = f"{os.sep}hub{os.sep}"


def pytest_runtest_logstart(nodeid, location):  # noqa: ANN001, ANN201
    global _CURRENT_TEST
    _CURRENT_TEST = nodeid


def _current_task_label() -> str:
    """The asyncio task this checkout happened under, or why there is not one.

    F292's standing hypothesis is *"a fire-and-forget `asyncio` task created during the
    previous test"*. A task's name and the qualified name of its coroutine are what
    distinguish that from a checkout made on the test's own path, and neither is
    recoverable from a stack once the task is gone - so it is recorded here.
    """
    try:
        task = asyncio.current_task()
    except RuntimeError:  # pragma: no cover - diagnostic only
        return "<no running loop>"
    if task is None:  # pragma: no cover - diagnostic only
        return "<no task>"
    coroutine = task.get_coro()
    return f"{task.get_name()} running {getattr(coroutine, '__qualname__', '?')}"


def _checkout_origin():
    """A few frames of this checkout's caller, from this repository only.

    Deliberately a raw frame walk rather than `traceback.extract_stack`: the latter
    resolves source text through `linecache` for every frame, and this runs on every
    checkout in a 3,900-test suite. Filenames, line numbers and function names are
    what identify the caller; the source line is not needed.

    The greenlet hop is not optional, and the first version of this function did not
    have it: SQLAlchemy runs the synchronous half of every async call inside a greenlet
    (`util._concurrency_py3k.greenlet_spawn`), and a greenlet's frame chain **ends at
    its own entry point**. Walking `f_back` from a pool event therefore reaches the
    pool and stops, with the code that opened the session on the *parent* greenlet's
    stack and unreachable. Measured on a forced reproduction: without the hop the only
    frame this returned was the listener's own, which names nothing.
    """
    roots = [sys._getframe(2)]  # skip this function and the event listener that called it
    try:
        import greenlet

        current = greenlet.getcurrent()
        hops = 0
        while current is not None and hops < 5:
            current = current.parent
            hops += 1
            if current is not None and current.gr_frame is not None:
                roots.append(current.gr_frame)
    except Exception:  # pragma: no cover - diagnostic only
        pass

    frames = []
    for root in roots:
        frame = root
        depth = 0
        while frame is not None and depth < 80 and len(frames) < 6:
            filename = frame.f_code.co_filename
            if _REPO_MARKER in filename and "site-packages" not in filename:
                frames.append(f"{Path(filename).name}:{frame.f_lineno} {frame.f_code.co_name}")
            frame = frame.f_back
            depth += 1
    return tuple(frames)


@event.listens_for(engine.sync_engine, "checkout")
def _f292_record_checkout(dbapi_connection, connection_record, connection_proxy):  # noqa: ANN001
    label = f"{_CURRENT_TEST} [task: {_current_task_label()}]"
    _CHECKED_OUT[id(connection_record)] = (
        label,
        _checkout_origin(),
        weakref.ref(connection_record),
    )
    _f292_remember(connection_record, dbapi_connection, label)


@event.listens_for(engine.sync_engine, "checkin")
def _f292_record_checkin(dbapi_connection, connection_record):  # noqa: ANN001
    _CHECKED_OUT.pop(id(connection_record), None)


@event.listens_for(engine.sync_engine, "close")
def _f292_record_close(dbapi_connection, connection_record):  # noqa: ANN001
    _CHECKED_OUT.pop(id(connection_record), None)


# ---------------------------------------------------------------------------
# The second half of the diagnostic, added 2026-09-08 after the eighth occurrence.
#
# INSTRUMENT, NOT A FIX. Everything below only records. It changes what no fixture does,
# and a green run stays exactly as quiet as it was before.
#
# Why the registry above was not enough, and why its five identical negatives are not
# the evidence the ledger read them as. `_CHECKED_OUT` is emptied on checkin **and on
# close**. SQLAlchemy fires `dispatch.close` *before* it attempts the close, and
# unconditionally (`pool/base.py:877-886`); both `_close_connection` (`:371-384`) and
# `_finalize_fairy` (`:1006-1011`) then swallow a failure into the `sqlalchemy.pool`
# logger. So a connection SQLAlchemy has silently given up on, whose SQLite file handle
# is still open, is *guaranteed* to print "no connection checked out". That negative was
# structural, not informative.
#
# Two things are recorded instead, one per silent path:
#
#   1. Every ERROR the `sqlalchemy.pool` logger emits, kept until the failure path wants
#      it. pytest discards the log of a *passing* test, and the passing test is the one
#      that makes the leak; the failure lands in the next test's setup, which logged
#      nothing.
#   2. The state of every connection the registry has ever seen, whether or not it is
#      still checked out - because the interesting one is precisely the one that is not.
#
# If either names the holder, F292 is named. If both stay silent at the next occurrence
# that is a result too: it puts the holder outside SQLAlchemy's bookkeeping altogether.


class _PoolErrorRecorder(logging.Handler):
    """Retain `sqlalchemy.pool` ERROR records so the failure path can print them.

    Every path where SQLAlchemy gives up on a connection but may leave its SQLite handle
    open writes to exactly one place - `pool.logger.error` in `_close_connection`
    (`pool/base.py:377`) and in `_finalize_fairy` (`:1008`, `:1031`) - and nowhere else.
    Bounded, and formatted only on the failure path, so a green run pays for an append
    that never happens.

    `emit` can be reached from the aiosqlite worker thread as well as the main one;
    `logging.Handler.handle` already holds the handler lock and `deque.append` is atomic.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.records: "collections.deque[str]" = collections.deque(maxlen=50)

    def emit(self, record: logging.LogRecord) -> None:
        # Suppressed rather than handled: a diagnostic must never be able to raise from
        # inside `logging`, which would replace the error it exists to explain.
        with contextlib.suppress(Exception):
            self.records.append(f"[{record.name}] {self.format(record)}")


_POOL_ERRORS = _PoolErrorRecorder()

# Attached to the parent logger, not to a pool's own: a pool logs under
# `sqlalchemy.pool.impl.<PoolClass>` (measured - `AsyncAdaptedQueuePool` for this URL),
# the engine is disposed once per test so those come and go, and they propagate. The
# level is only ever *lowered* to ERROR and never below, so nothing verbose is switched
# on - with echo off, `pool.logger` is the plain module logger and its default WARNING
# already admits ERROR, so this guards against a stricter config rather than changing the
# default one.
_POOL_LOGGER = logging.getLogger("sqlalchemy.pool")
if _POOL_LOGGER.getEffectiveLevel() > logging.ERROR:
    _POOL_LOGGER.setLevel(logging.ERROR)
_POOL_LOGGER.addHandler(_POOL_ERRORS)


#: Every connection the registry has *ever* seen, keyed by `id(connection_record)`.
#:
#: What is stored is the **aiosqlite `Connection`** - not the record, not the DBAPI
#: adapter - because that is the one layer which both carries the leak signature and can
#: be weakly referenced. Measured against the installed SQLAlchemy 2.0.50 / aiosqlite
#: 0.22.1 rather than assumed: `_ConnectionRecord` is weakref-able,
#: `AsyncAdapt_aiosqlite_connection` is **not**, `sqlite3.Connection` is **not**, and
#: `aiosqlite.Connection` **is**. The record alone would not do: SQLAlchemy sets
#: `record.dbapi_connection = None` when it closes one, so the object holding the file
#: becomes unreachable from the record at exactly the moment it becomes interesting.
#:
#: Weak, so this cannot keep alive a connection that would otherwise be collected. A
#: collected aiosqlite `Connection` drops its `sqlite3.Connection` with it, and that
#: object's own finaliser closes the file - so a collected one cannot be the holder, and
#: pruning it loses nothing.
_EVER_SEEN: "dict[int, tuple[str, weakref.ref]]" = {}

#: Prune `_EVER_SEEN` of dead entries once it passes this, then raise it. The suite
#: disposes the engine once per test, so without this the dict grows with the test count.
_EVER_SEEN_PRUNE_AT = 512

#: At most this many open connections are listed; the counts line carries the rest.
_EVER_SEEN_REPORT_LIMIT = 12


def _f292_remember(connection_record, dbapi_connection, label: str) -> None:  # noqa: ANN001
    """Record this checkout in the ever-seen registry. Never raises."""
    global _EVER_SEEN_PRUNE_AT
    try:
        _EVER_SEEN[id(connection_record)] = (label, weakref.ref(dbapi_connection._connection))
    except Exception:  # pragma: no cover - diagnostic only
        return
    if len(_EVER_SEEN) > _EVER_SEEN_PRUNE_AT:
        for key in [key for key, (_, ref) in _EVER_SEEN.items() if ref() is None]:
            del _EVER_SEEN[key]
        _EVER_SEEN_PRUNE_AT = max(512, len(_EVER_SEEN) * 2)


def _aiosqlite_state(inner):  # noqa: ANN001, ANN201
    """How this aiosqlite connection stands, or `None` if its sqlite3 handle is closed.

    `aiosqlite.Connection.stop()` sets `_running = False` immediately and then *queues*
    the only real `sqlite3.Connection.close()` onto its worker thread, returning a future
    nobody awaits (`aiosqlite/core.py:116-132`). SQLAlchemy's terminate path on this
    dialect ends there, which is why it is structurally incapable of failing loudly.

    That gives the leak an exact signature: `_running` already `False` - stop was
    called - while `_connection` is still not `None`, meaning the close was queued, never
    ran, and the file lock is still held. Measured on the installed 0.22.1: a stop whose
    worker thread *is* draining leaves the thread dead, `_running` False and `_connection`
    None within milliseconds, so the two outcomes are distinguishable here.

    Every failure mode is swallowed into the returned string - a diagnostic must not be
    able to replace the error it is diagnosing.
    """
    try:
        if inner._connection is None:
            return None
        running = inner._running
        alive = inner._thread.is_alive()
        try:
            in_transaction = "IN TRANSACTION" if inner.in_transaction else "idle"
        except Exception as exc:  # pragma: no cover - diagnostic only
            in_transaction = f"in_transaction unreadable ({type(exc).__name__})"
        state = (
            f"sqlite3 handle OPEN, {in_transaction}, "
            f"worker thread {'alive' if alive else 'DEAD'}, _running={running}"
        )
        if not running:
            state += "  <-- stop() was called and the close never ran: THIS ONE LEAKED"
        elif not alive:
            state += "  <-- worker thread died with the connection still open"
        return state
    except Exception as exc:  # pragma: no cover - diagnostic only
        return f"unreadable ({type(exc).__name__})"


def _f292_pool_errors() -> str:
    """What `sqlalchemy.pool` logged at ERROR, which pytest would otherwise have discarded."""
    if not _POOL_ERRORS.records:
        return (
            "  pool log: `sqlalchemy.pool` logged NO error this session.\n"
            "  pool log: that is a result rather than a blank - it rules out every path\n"
            "  pool log: where SQLAlchemy reported giving up on a connection."
        )
    lines = [f"  pool log: {len(_POOL_ERRORS.records)} ERROR record(s) from `sqlalchemy.pool`:"]
    for text in _POOL_ERRORS.records:
        lines.extend(f"  pool log:     {line}" for line in text.splitlines())
    return "\n".join(lines)


def _f292_ever_seen(stage: str) -> str:
    """Every connection ever checked out whose sqlite3 handle is still open, at `stage`.

    Sampled at every stage rather than once, and the parameter is the whole point of
    it. The ninth occurrence (run 34205295463) computed this census only at report
    time - which is *after* `PRAGMA busy_timeout=30000` has expired - and it came back
    empty. That reads as "nothing this process opened held the file" and means no such
    thing: a holder that closed its handle during the 30-second wait and was collected
    is invisible to a sample taken at the end of that wait. The `before dispose` and
    `before drop_all` samples are taken before the wait begins, so a holder that lets
    go during it appears there and nowhere else.

    An empty census at `at failure` beside a populated one at `before dispose` is
    therefore a *result*: the holder released while the DROP was waiting. Empty at
    every stage is the stronger negative - no pooled connection of this process was
    ever a candidate.
    """
    marker = f"  [{stage}] ever-seen:"
    total = len(_EVER_SEEN)
    seen = [(label, ref()) for label, ref in _EVER_SEEN.values()]
    collected = sum(1 for _, inner in seen if inner is None)
    open_ones = []
    for label, inner in seen:
        if inner is None:
            continue
        state = _aiosqlite_state(inner)
        if state is not None:
            open_ones.append((label, state))
    lines = [
        f"{marker} {total} connection(s) recorded, {collected} already collected, "
        f"{len(open_ones)} with an OPEN sqlite3 handle"
    ]
    if not open_ones:
        lines.append(f"{marker} no connection this process opened still held the file here.")
        return "\n".join(lines)
    for label, state in open_ones[:_EVER_SEEN_REPORT_LIMIT]:
        lines.append(f"{marker} last checked out by {label}")
        lines.append(f"{marker}     {state}")
    if len(open_ones) > _EVER_SEEN_REPORT_LIMIT:
        lines.append(f"{marker} ... and {len(open_ones) - _EVER_SEEN_REPORT_LIMIT} more")
    return "\n".join(lines)


def _in_transaction(connection_record) -> str:  # noqa: ANN001
    """Whether this record's connection has an open transaction, or why we cannot say.

    `aiosqlite.Connection.in_transaction` is a plain attribute read forwarding to the
    underlying `sqlite3.Connection`; it schedules nothing on the connection's worker
    thread or its event loop, so it is safe to read here even when the loop that
    created the connection is gone (measured 2026-09-05). Every failure mode is
    swallowed into the returned string - a diagnostic must not be able to replace the
    error it is diagnosing.
    """
    try:
        dbapi_connection = connection_record.dbapi_connection
        if dbapi_connection is None:
            return "closed"
        return "IN TRANSACTION" if dbapi_connection._connection.in_transaction else "idle"
    except Exception as exc:  # pragma: no cover - diagnostic only
        return f"unknown ({type(exc).__name__})"


def _f292_snapshot(stage: str) -> str:
    """Pool state, the checked-out registry, and the ever-seen census, all at `stage`.

    Every line here is sampled at the moment of the call. That matters because the two
    early stages run *before* the DROP starts waiting out its 30-second busy timeout,
    and the failure stage runs after - so a holder that releases during the wait is
    only ever visible in the early two. See `_f292_ever_seen`.

    Built on the green path too - twice per test, in the `app` fixture's reset - and
    discarded unless the reset raises, so the census is now paid for on every test
    rather than only on the failure path. Measured before it was accepted, at a full
    `_EVER_SEEN` (512 entries, all collected - the CI shape, where 495 of 506 were):
    **76 us per snapshot, ~0.6 s across a 4,000-test suite** that takes 15-25 minutes.
    The cost is O(size of `_EVER_SEEN`) rather than O(open connections), because a
    collected weakref still has to be dereferenced; `_EVER_SEEN_PRUNE_AT` is what
    bounds the dict and therefore this.
    """
    lines = [f"  [{stage}] pool.status()={_REAL_ENGINE.sync_engine.pool.status()!r}"]
    if not _CHECKED_OUT:
        lines.append(f"  [{stage}] registry: no connection checked out")
    for nodeid, origin, record_ref in list(_CHECKED_OUT.values()):
        record = record_ref()
        state = "collected" if record is None else _in_transaction(record)
        lines.append(f"  [{stage}] held by {nodeid} -> {state}")
        for frame_line in origin:
            lines.append(f"  [{stage}]     at {frame_line}")
    lines.append(_f292_ever_seen(stage))
    return "\n".join(lines)


def _f292_report(*snapshots: str) -> str:
    """The failure-path printout. The pool log is cumulative; every other line is staged.

    `_f292_pool_errors` is deliberately *not* per-stage: `_PoolErrorRecorder` records
    continuously from import, so its silence is a fact about the whole session rather
    than about the moment it was read. Everything else lives inside a snapshot, so it
    carries the stage it was taken at.
    """
    return (
        "\n"
        + "=" * 78
        + "\nF292 DIAGNOSTIC: the schema reset failed. Who was holding the database:\n"
        + "\n".join(snapshots)
        + "\n"
        + _f292_pool_errors()
        + "\n(`pool.status()` after the dispose counts a *new* pool and cannot see a "
        "connection\nchecked out from the old one; the registry lines can. The two early "
        "stages are\nsampled before the DROP waits out its busy timeout and the last one "
        "after, so a\nholder that releases during the wait shows only in the early two. "
        "See F292 in\nscripts/drive/FINDINGS.md.)\n" + "=" * 78 + "\n"
    )


@pytest_asyncio.fixture(autouse=True)
async def _no_connection_outlives_its_event_loop():
    """Return every pooled connection at the end of each test, before its loop is gone.

    The other half of the F285 fix, and the half that is not obvious. A StaticPool held
    exactly one connection forever, so nothing was ever *reused across* tests — the bug
    was that everything shared it *within* one. Moving to a real pool fixed the sharing
    and introduced the reuse: `pytest-asyncio` builds a fresh event loop per test, an
    aiosqlite connection's futures belong to the loop that created them, and a pooled
    connection checked out by the next test is bound to a loop that no longer exists.

    Measured, before this fixture existed: 62 failures across 11 files, 57 of them
    `RuntimeError: await wasn't used with future` or `ValueError: The future belongs to
    a different loop`. None of them was a product defect; all of them were one
    connection outliving one event loop.

    `dispose()` here rather than `NullPool` on the engine, because the engine is built in
    product code (`hub/db/engine.py`) from the URL alone and takes no pool argument from
    a test. Disposing between tests keeps pooling *inside* a test — which is where the
    concurrency this change exists to support actually happens — and gives each test a
    pool with nothing carried over.
    """
    yield

    # Settle in-flight background runs BEFORE disposing, and the order is the whole point.
    # `_background_runs` is a module-level set in `agent_trigger`, so it outlives a test, and
    # `_await_background_run()` (test_agent_trigger.py:44) awaits *everything* in it rather
    # than only this test's tasks. Disposing the engine underneath a run still in flight takes
    # away the connection it needs to finish, so it never completes, never reaches the
    # `set.discard()` done-callback, and stays in the set — and the next test to call that
    # helper awaits a task belonging to an event loop that no longer exists.
    #
    # That is one failure (`test_the_timeline_reports_what_a_run_wrote_outside_its_workspace`),
    # it was caused by the dispose above rather than found by it, and cancelling first is what
    # makes the two safe together. A test that already cancelled its own runs leaves an empty
    # set and finds this a no-op.
    #
    # Cancelling is no longer terminal, which is why this settles to a fixed point instead of
    # doing one pass. Since F286 a run whose tail raises — cancellation included — hands its
    # input back and releases the queue, and that release can legitimately schedule the same
    # agent again (`turn_scheduler.redrain_queued_agents` -> `trigger_agent_directly`), which
    # registers a *new* task in this very set while the `gather` above it is still running. The
    # single pass ended in `_background_runs.clear()`, so that successor was dropped from the
    # set rather than settled: it stayed pending on an event loop that closed moments later, and
    # every subsequent test in the process died in this fixture on `task.cancel()` with
    # `RuntimeError: Event loop is closed`. Measured 2026-09-05 on `test_inbound_queue.py`
    # (`test_queue_status_probes_the_bound_runner_not_the_agent_name` leaks the task; the error
    # surfaces on the test *after* it), 10 errors across three files in one chunk.
    #
    # So: discard only what this pass actually settled, and loop while the set refills. The
    # chain is bounded in the product by `DELIVERY_ATTEMPT_LIMIT` (3) — an entry that keeps
    # failing is withdrawn rather than redelivered — so a handful of passes is a real fixed
    # point and not a hopeful one. The cap is a backstop against a future unbounded respawn,
    # and it fails loudly: a leak that poisons later tests is worth an error on the test that
    # leaked rather than a confusing one on the next.
    import hub.api.v1.agent_trigger as _agent_trigger

    # The dispose is in a `finally` deliberately, and it is the whole of task 3.8 of
    # `openspec/changes/2026-09-07-a-dead-connection-is-never-handed-back-out`. The cap's
    # `raise` below used to sit *before* it, so hitting the cap skipped the dispose and carried
    # the entire pool into the next test's event loop — the fixture that exists to stop a
    # connection outliving its loop stopped doing so exactly when something had already gone
    # wrong, turning one loud failure into a cascade of confusing ones on later tests. The
    # `AssertionError` still propagates; it just no longer takes the cleanup with it.
    #
    # This is a test-harness change and is **not** a claim to resolve `F292`.
    try:
        for _ in range(_MAX_BACKGROUND_SETTLE_PASSES):
            leftover = list(_agent_trigger._background_runs)
            if not leftover:
                break
            for task in leftover:
                task.cancel()
            await asyncio.gather(*leftover, return_exceptions=True)
            # Not `clear()`: a successor scheduled during the `gather` is in the set by now,
            # and this pass has not settled it. The `set.discard()` done-callbacks fire via
            # `call_soon` and may not have run yet, so the settled tasks are removed here
            # explicitly.
            _agent_trigger._background_runs.difference_update(leftover)
        else:
            still_running = list(_agent_trigger._background_runs)
            _agent_trigger._background_runs.clear()
            raise AssertionError(
                f"background runs did not settle in {_MAX_BACKGROUND_SETTLE_PASSES} passes; "
                f"{len(still_running)} still registered: {still_running!r}"
            )
        await _settle_every_other_task()
    finally:
        await _REAL_ENGINE.dispose()
        _forget_module_level_background_state()


async def _settle_every_other_task() -> None:
    """Cancel every task the test left on its loop, to a fixed point, before the loop closes.

    `pytest-asyncio` closes each test's loop through `asyncio.Runner`, which cancels what is left
    and waits for it -- once. A task cancelled there whose done-callback schedules another
    (`project_checks._ended` schedules `_replace` / `_check_shared_failure_again`; a landing job's
    end arms the queue again) creates that one after the snapshot, and it stays pending on a loop
    that is about to close. It also stays in its module's registry (`project_checks._pending`,
    `_inflight`), so the next test on the worker to call `project_checks.drain()` gathers it:
    `RuntimeError: ... got Future <_GatheringFuture pending> attached to a different loop` at
    `test_a_checks_send_back_returns_accepted_evidence.py:294` (AW-46..53, AW-60, AW-61), the test
    after one that ended with a check run still in flight.

    Every task rather than a list of registries: what matters is that nothing outlives the loop,
    whichever module scheduled it. Done-callbacks get a turn of the loop after each pass, so the
    registries' own `discard` callbacks run while the loop can still run them."""
    current = asyncio.current_task()
    for _ in range(_MAX_BACKGROUND_SETTLE_PASSES):
        leftover = [task for task in asyncio.all_tasks() if task is not current]
        if not leftover:
            return
        for task in leftover:
            task.cancel()
        await asyncio.gather(*leftover, return_exceptions=True)
        await asyncio.sleep(0)
    still = [task for task in asyncio.all_tasks() if task is not current]
    raise AssertionError(
        f"tasks did not settle in {_MAX_BACKGROUND_SETTLE_PASSES} passes; "
        f"{len(still)} still pending: {still!r}"
    )


def _forget_module_level_background_state() -> None:
    """Drop what the Hub's background modules remember about the loop that is closing.

    In production there is one loop for the life of the process. Here each test has its own, and
    these hold its tasks, and locks and semaphores bound to it. The per-loop ones are keyed by
    `id(loop)`, which CPython reuses: the next test's loop is often allocated where the last one
    was, and would be handed the previous loop's primitive -- held, or bound elsewhere."""
    import hub.assigned_task_start as _assigned_task_start
    import hub.known_failing as _known_failing
    import hub.landing_queue as _landing_queue
    import hub.project_checks as _project_checks
    import hub.pull_requests as _pull_requests
    import hub.read_memo as _read_memo
    import hub.review_on_completion as _review_on_completion
    import hub.send_back_restart as _send_back_restart

    for registry in (
        _project_checks._inflight,
        _project_checks._inflight_tips,
        _project_checks._superseded,
        _project_checks._processes,
        _project_checks._starting,
        _project_checks._pending,
        _project_checks._semaphores,
        _project_checks._fast_waiters,
        _project_checks._waiting_for_slot,
        _landing_queue._jobs,
        _landing_queue._timers,
        _landing_queue._locks,
        _landing_queue._batching,
        _landing_queue._batch_waiters,
        _known_failing._locks,
        _known_failing._running_on,
        _known_failing._pending,
        _assigned_task_start._in_flight,
        _assigned_task_start._locks,
        _send_back_restart._in_flight,
        _send_back_restart._locks,
        _pull_requests._asking,
        _pull_requests._watching,
        _pull_requests._rewatch,
        _review_on_completion._locks,
        _review_on_completion._pending,
        # A kept answer is of the last test's database, and its future of the last test's loop.
        _read_memo._entries,
    ):
        registry.clear()
    # The Hub's check concurrency a test set (FR-10) is not the next test's.
    _project_checks._concurrency = None


@pytest.fixture(autouse=True)
def _module_level_async_primitives_are_per_test():
    """Rebuild every module-level `asyncio` primitive around each test.

    `pytest-asyncio` builds a fresh event loop per test, but a module-level
    `asyncio.Lock` outlives it. Since 3.10 such a lock binds to a loop on its first
    *contended* acquire and refuses every other loop afterwards, so a lock left **held**
    by one test poisons every later test that contends for it. The uncontended fast path
    in `Lock.acquire` never consults the loop, which is exactly why this is intermittent
    rather than constant: it needs two coroutines to want the same lock.

    Measured, CI run 35333792012 (`6fbcf10`):

        tests/test_flow_holds_the_loop_requirements.py::
          test_one_turn_finishing_answers_for_itself_and_not_for_its_siblings
        hub/turn_scheduler.py:283  async with _lock_for(project_id, agent), ...
        RuntimeError: <asyncio.locks.Lock object at 0x7f8bc79ce0d0 [locked]>
                      is bound to a different event loop

    `[locked]` is the whole point, and it names the previous test rather than this one.
    The holder was a background run that `_no_connection_outlives_its_event_loop` above
    cancelled while it was inside that `async with`; the loop closed before the unwinding
    released the lock, and `turn_scheduler._agent_locks` — a module-level dict keyed by
    `(project_id, agent)`, which nothing ever cleared — handed the same held object to the
    next test that asked for that project and agent. Both halves of the key repeat across
    tests constantly (`proj-test`, `dev`), so "the next test" is usually soon.

    Only `_agent_locks` has been observed failing. The other four are reset on the
    strength of being the same shape — module-level, awaited from request paths any test
    can reach — and not on any observation, which is why they are listed rather than
    described.

    Reassignment rather than `monkeypatch.setattr`, deliberately: monkeypatch restores the
    *stale* object at teardown, which is precisely what is being removed. Every one of
    these is read as a module global at its use site rather than captured at import, so
    rebinding the attribute is what later calls see — checked per module, not assumed.

    Both sides of the `yield`, so a test starts clean whatever ran before it and leaves
    nothing behind whatever it did itself. This is a test-harness change: in production
    there is one event loop for the life of the process, and none of these is ever
    rebound.
    """

    def _rebuild() -> None:
        import hub.api.v1.checkpoints as _checkpoints
        import hub.conversation_titles as _conversation_titles
        import hub.native_dialog as _native_dialog
        import hub.turn_scheduler as _turn_scheduler
        import hub.worker as _worker

        _turn_scheduler._agent_locks.clear()
        _checkpoints._checkpoint_claims_lock = asyncio.Lock()
        _native_dialog._lock = asyncio.Lock()
        _conversation_titles._gate = asyncio.Semaphore(
            _conversation_titles.MAX_CONCURRENT_TITLE_RUNS
        )
        _worker._gate = asyncio.Semaphore(_worker.MAX_CONCURRENT_WORKER_RUNS)

    _rebuild()
    yield
    _rebuild()


@pytest.fixture(autouse=True)
def _a_diagnostic_git_is_not_timed_by_the_machines_load(monkeypatch):
    """The approval-hold diagnostic bounds each git it spawns at
    `DIAGNOSTIC_GIT_TIMEOUT_SECONDS` (5 s), and says "the Hub could not ask git" past it. A loaded
    machine running the suite's workers took longer than that to start and run one `git` on a
    two-commit repository (AW-41: `TimeoutExpired ... after 5 seconds` in a test that only meant
    "no hold"), so in the suite the bound is what the machine allows, not what the product allows.
    Kept below the transition's own 60 s so a test can still tell the two apart; a test of what a
    timeout does raises one itself (`test_a_git_that_cannot_be_asked_refuses_approval.py`)."""
    from hub import task_integration

    monkeypatch.setattr(task_integration, "DIAGNOSTIC_GIT_TIMEOUT_SECONDS", 50)


#: The bound a Hub module's own git gets in the suite (AW-157), the same as a test's own
#: (`_git_timeout.GIT_TIMEOUT`).
SUITE_GIT_TIMEOUT_SECONDS = 300


@pytest.fixture(autouse=True)
def _the_hubs_own_git_is_not_timed_by_the_machines_load(monkeypatch):
    """The same reasoning as the diagnostic's above, for the Hub's other git bounds (AW-157). In
    one landing batch the Hub's own `git status --porcelain`, `worktree add` and `rev-parse` ran past
    `worktrees`' 30 s, a footprint's past its 15 s (so it fell back to `paths` and the test read
    that instead of `git`), and an approval's `merge-tree` past `task_integration`'s 60 s; each test
    passed re-run serially. What these tests decide is what the Hub does with git's answer, not how
    fast a loaded machine gives it. A test of what a timeout does sets its own, after this.

    `task_integration.GIT_TIMEOUT_SECONDS` is a context variable that a diagnostic sets lower for
    its own spawns, so it is replaced with one whose default is the suite's, rather than set."""
    import contextvars

    from hub import project_repository, requirement_evidence, task_integration, worktrees

    monkeypatch.setattr(worktrees, "_GIT_TIMEOUT_SECONDS", SUITE_GIT_TIMEOUT_SECONDS)
    monkeypatch.setattr(project_repository, "_GIT_TIMEOUT_SECONDS", SUITE_GIT_TIMEOUT_SECONDS)
    monkeypatch.setattr(
        requirement_evidence, "FOOTPRINT_GIT_TIMEOUT_SECONDS", SUITE_GIT_TIMEOUT_SECONDS
    )
    monkeypatch.setattr(
        task_integration,
        "GIT_TIMEOUT_SECONDS",
        contextvars.ContextVar("git_timeout_seconds", default=SUITE_GIT_TIMEOUT_SECONDS),
    )


@pytest.fixture(autouse=True)
async def _a_flow_fires_early_only_where_a_test_asks():
    """`flow_advance` asks for a flow's firing a few seconds after its work moves. In a test that
    is a firing nobody arranged, landing mid-test on whatever scheduler the test installed, so the
    wait is set beyond any test's length and every request still waiting is cancelled at the end.
    `test_a_flow_advances_when_its_work_moves.py` sets the wait to zero to drive it."""
    from hub import flow_advance

    flow_advance.DEBOUNCE_SECONDS = 3600
    yield
    pending = list(flow_advance._in_flight)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    flow_advance._in_flight.clear()
    flow_advance._scheduled.clear()


@pytest.fixture(autouse=True)
def _no_stream_outlives_its_test():
    """`sse_manager` and `task_stage_push` are module state. A stream one test opened and never
    closed made every later test in that worker "listened to", so each task write there queued a
    stage derivation in the background: its statements landed inside another test's statement
    count (`test_the_board_stays_within_25_statements`: 42 for 25) and it called a stub meant to
    see no call (`test_nothing_is_derived_while_nobody_listens`) -- CI run 46158713255, both
    green alone. Each test starts with nobody listening and nothing queued."""
    from hub import task_stage_push
    from hub.sse import sse_manager

    sse_manager._subscribers.clear()
    sse_manager._operator_subscribers.clear()
    task_stage_push._pending.clear()
    task_stage_push._running.clear()
    yield
    task_stage_push._pending.clear()


def assert_engine_is_disposable() -> None:
    """Refuse to drop tables on any database this process did not create for itself.

    The backstop for the assignment above: the environment is only one way the engine
    can end up bound to real data (an edited conftest, a `.env` discovered from the
    working directory, a future embedder). Whatever the route, the cost of being wrong
    is a destroyed database that no test failure reports — so the check lives next to
    the destruction, not only next to the configuration.

    This used to require `":memory:" in url`, which was safe for the reason that made
    F285 possible: an in-memory database cannot be anybody's data. A file can be, so the
    guard now has to be positive rather than incidental — the database must live inside
    the temporary directory `_TEST_DB_DIR` that this process created moments ago. No
    operator database can be in there, and unlike the old check this one also rejects a
    file that merely *looks* like a test database.
    """
    # `make_url` rather than `engine.url.database`: the guard's own tests substitute a stand-in
    # engine whose `url` is a plain string, deliberately, so that checking the guard does not
    # require binding a real engine to a file. Parsing a string covers both.
    from sqlalchemy.engine import make_url

    url = str(engine.url)
    try:
        database = make_url(url).database
    except Exception:  # pragma: no cover - an unparseable URL is certainly not ours
        database = None
    inside_owned_tempdir = False
    if database:
        try:
            inside_owned_tempdir = Path(database).resolve().parent == Path(_TEST_DB_DIR).resolve()
        except OSError:  # pragma: no cover - an unresolvable path is simply not ours
            inside_owned_tempdir = False
    if not inside_owned_tempdir:
        raise RuntimeError(
            f"Refusing to run the Hub suite against {url!r}: its fixtures drop every "
            f"table, and this database is not the one this process created under "
            f"{_TEST_DB_DIR!r}. Unset DATABASE_URL and run again."
        )


assert_engine_is_disposable()


async def seed_test_project() -> None:
    """Create `proj-test` and its API key, before the seeders that iterate projects.

    Ordering is load-bearing: `init_db` seeds default runners and charters for every
    project it finds, so a project created afterwards would come up with neither.
    """
    async with async_session_factory() as session:
        session.add(Project(id=TEST_PROJECT_ID, name=TEST_PROJECT_NAME))
        session.add(
            ApiKey(id=TEST_API_KEY, project_id=TEST_PROJECT_ID, label="bootstrap", revoked=False)
        )
        await session.commit()


@pytest_asyncio.fixture
async def app(monkeypatch):
    application = create_app()

    # `init_db` runs `alembic upgrade head` for a file database and skips it for
    # `:memory:` — so moving this suite off `:memory:` for F285 would otherwise have
    # started applying ~90 migrations on every one of the 1,500+ tests that use this
    # fixture, against a schema `create_all` had just built. That is minutes of wall
    # clock per run and a swallowed WARNING per test, in exchange for nothing: the
    # suite's schema comes from `create_all`, which is what it has always come from.
    #
    # Patched here, per test, rather than on the module: `test_migrations.py` imports
    # `_run_alembic_upgrade` inside the one test that must see the real thing
    # (`test_init_db_runs_alembic_for_file_db`), and that test does not take this
    # fixture. A module-level swap would have silently turned it into a no-op assertion.
    import hub.db.engine as _engine_module

    async def _skip_alembic() -> None:
        return None

    monkeypatch.setattr(_engine_module, "_run_alembic_upgrade", _skip_alembic)

    # Empty the pool before the schema reset, not only after the test.
    #
    # `drop_all` is a schema change, and SQLite will not make one while another connection
    # holds the database open — in WAL that surfaces as `OperationalError: database is
    # locked` once the busy timeout expires, which is how CI failed at the *setup* of
    # `test_a_wedged_review_is_restaffed_to_a_real_reviewer` on Linux (run 33913450471,
    # 3957 passed, this the only error). The teardown fixture disposes after each test, but
    # a test that leaves a live `JobScheduler` — which that file does — can still be holding
    # a checked-out connection when the next test starts. Disposing here makes the reset
    # depend on this fixture rather than on the previous test having tidied up.
    #
    # This is contention the suite did not have on `:memory:`, where there were no file
    # locks at all. It is the cost of the pool that fixes F285, and it is paid here.
    _f292_before_dispose = _f292_snapshot("before dispose")
    await _REAL_ENGINE.dispose()
    # F292's fix: the pool is empty, so every connection from here on opens a file no earlier
    # test has touched. The dispose above is kept - it closes idle connections, so their file
    # can actually be deleted - and so is the reset below, which on the fresh copy of the schema
    # template finds every table already built and confirms that under one write lock.
    _move_to_a_fresh_database_file()
    _f292_before_drop = _f292_snapshot("before drop_all")

    # ASGITransport does not trigger the FastAPI lifespan, so we run init_db
    # (create_all + the instance operator credential) explicitly before each test.
    assert_engine_is_disposable()
    try:
        async with engine.begin() as connection:
            # `engine.begin()` does NOT hold the write lock across this block, and every
            # F292 instrument so far has assumed it does. Measured 2026-09-10, three ways:
            #
            #   * `driver_connection.in_transaction` is **False** after the first `DROP` —
            #     SQLAlchemy's pysqlite/aiosqlite dialect emits no `BEGIN` until a DML
            #     statement, and DDL is not DML. No `BEGIN` reaches the driver at all.
            #   * so each of the ~90 `DROP`s runs in **autocommit**, taking and releasing
            #     the write lock ~90 times rather than once.
            #   * a foreign connection opened mid-block **took the write lock between two
            #     `DROP`s**, and the next `DROP` then failed `database is locked` after the
            #     full busy timeout — the exact CI signature, reproduced in isolation.
            #
            # That is why CI fails on `DROP TABLE requirement_drift` rather than on the
            # first table, and why `[before drop_all]`'s census is structurally unable to
            # see the holder: the vulnerable window opens ~90 times *after* that sample is
            # taken, and a holder only has to arrive in one of them.
            #
            # `BEGIN IMMEDIATE` takes the write lock up front and keeps it for the whole
            # reset, so there is one window instead of ninety and a competing writer waits
            # for us rather than us for it. Measured: with it, the same foreign connection
            # is refused the lock and the remaining `DROP`s proceed cleanly.
            #
            # This does not name what writes during the reset, and it is not a claim to
            # have done so — it removes the race those writes have to win. If F292 survives
            # this, the holder arrives before the reset rather than during it, which is a
            # different finding and a much narrower one.
            if connection.dialect.name == "sqlite":
                await connection.exec_driver_sql("BEGIN IMMEDIATE")
            # The fresh file is a copy of `_schema_template()`, so there is nothing to drop and
            # `create_all` only confirms each table is there; it creates one only if a model was
            # added after the template was built.
            await connection.run_sync(Base.metadata.create_all)
    except Exception:
        # The F292 diagnostic above, printed only on the failure path. pytest shows
        # captured stderr under "Captured stderr setup" for an ERROR at setup, which is
        # exactly where this failure lands.
        sys.stderr.write(
            _f292_report(_f292_before_dispose, _f292_before_drop, _f292_snapshot("at failure"))
        )
        raise
    # The Hub's own spans wait in memory for a writer the suite never starts (ASGITransport runs no
    # lifespan); a test flushes them itself (`traces.flush_spans`), and none may reach the next
    # test's fresh database (`everything-the-hub-does-is-in-a-trace`, D1).
    from hub import traces as _traces

    _traces.reset_spans()
    await seed_test_project()
    await init_db()
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        yield client


@pytest.fixture
def auth_headers():
    return {"Authorization": "Bearer aw_live_testkey_abcdefgh"}


# `_no_real_mcp_probe` was here, autouse, patching `launchability.probe_mcp_registered` to False
# under a docstring claiming every test therefore got the `cli` access path. That was false from
# `d279d22` — nothing had called the probe since — so the fixture patched a function no test path
# reached, and its docstring told anyone reading it the opposite of what the suite was exercising.
# Removed with the probe itself in `2026-09-07-an-agent-without-mcp-is-not-told-it-has-nothing`
# §4.4. Nothing shells out at trigger time now: the access path is the operator's `hub_client`, and
# what a run is *told* is decided from `Run.mcp_adapter_online_at`, a database fact. Do not add a
# fixture back here to "default the probe" — there is nothing to default.


@pytest.fixture
def add_agent(app):
    """Returns an async helper: `await add_agent(name, config=None, **columns)` -> name.

    Inserts an `Agent` row directly, the way the operator's create route would leave it, but
    without that route's runner probe, so it needs no runner CLI on PATH (CI has none). It
    replaced `POST /agents/register`, deleted with self-registration
    (`agents-no-longer-register-themselves`, design D4). Calling it again for an existing name
    merges `config` into the row, as re-registering did. Bind a runner with `bind_runner`.
    """
    from hub.utils import short_id

    async def _add(name, config=None, project_id="proj-test", **columns):
        async with async_session_factory() as session:
            row = (
                await session.execute(
                    select(Agent).where(Agent.project_id == project_id, Agent.name == name)
                )
            ).scalar_one_or_none()
            if row is None:
                session.add(
                    Agent(
                        id=f"agent-{short_id()}",
                        project_id=project_id,
                        name=name,
                        config=config or {},
                        **columns,
                    )
                )
            else:
                if config:
                    row.config = {**(row.config or {}), **config}
                for key, value in columns.items():
                    setattr(row, key, value)
            await session.commit()
        return name

    return _add


@pytest.fixture
def bind_runner(app, auth_headers):
    """Returns an async helper: `await bind_runner(agent_name, cli="claude")`.

    Creates a Runner and binds it to *agent_name*. Since runner-agent-charter-separation
    phase 1.3, `trigger_agent_directly` refuses to spawn an agent with no bound Runner —
    the old session/sync `agents.<name>.runner` string no longer selects which CLI/model
    to launch, only `Agent.runner_id` does. Any test that expects a real spawn (or to
    reach spawn-adjacent pre-flight checks) must bind one first, after the agent row
    exists (self-registered or session-synced).
    """

    async def _bind(agent_name, cli="claude", model=None):
        payload = {"name": f"{agent_name}-runner", "cli": cli}
        if model:
            payload["model"] = model
        created = await app.post(
            "/api/v1/projects/proj-test/runners", json=payload, headers=auth_headers
        )
        assert created.status_code == 201, created.text
        runner_id = created.json()["id"]
        bound = await app.patch(
            f"/api/v1/projects/proj-test/agents/{agent_name}",
            json={"runner_id": runner_id},
            headers=auth_headers,
        )
        assert bound.status_code == 200, bound.text
        return runner_id

    return _bind


@pytest.fixture
def start_run():
    """Returns an async helper: `run_id = await start_run(agent_name)`.

    A `running` run for *agent_name*, so a test can send as that agent: `POST /messages` takes a
    `from` other than the operator only with the `run_id` of that agent's live run (F261). Without
    one the send is the operator's, at depth zero (F258).
    """
    from hub.db.models import Run
    from hub.utils import short_id

    async def _start(agent_name, *, project_id="proj-test", turn_depth=0, conversation_id=None):
        run_id = f"run-{short_id()}"
        async with async_session_factory() as session:
            session.add(
                Run(
                    id=run_id,
                    project_id=project_id,
                    agent=agent_name,
                    status="running",
                    turn_depth=turn_depth,
                    conversation_id=conversation_id,
                )
            )
            await session.commit()
        return run_id

    return _start


@pytest.fixture
def drain_conversation():
    """Returns an async helper: `await drain_conversation(conversation_id)`.

    Marks a conversation's queued inbound entries delivered, standing in for a turn that
    actually consumed them. Archiving refuses while a conversation holds undelivered entries,
    so any test about what happens *after* archiving has to get past that guard first — and
    faking the state is honest here in a way that faking the guard would not be.
    """
    from sqlalchemy import update

    from hub.db.models import InboundQueueEntry

    async def _drain(conversation_id):
        async with async_session_factory() as session:
            await session.execute(
                update(InboundQueueEntry)
                .where(InboundQueueEntry.conversation_id == conversation_id)
                .values(state="delivered")
            )
            await session.commit()

    return _drain


@pytest.fixture(scope="session")
def _migration_template_dir(tmp_path_factory):
    """One directory per pytest session, shared by every xdist worker, for prepared migration climbs."""
    base = tmp_path_factory.getbasetemp()
    directory = (
        base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    ) / "migration-climbs"
    directory.mkdir(exist_ok=True)
    return directory


_REVISION_FILE_MEMO: "dict[int, object]" = {}


def _revision_file_memo(real_load, make):  # noqa: ANN001, ANN202
    """One memoising loader per process, however many tests install it (the real one is never wrapped twice)."""
    return _REVISION_FILE_MEMO.setdefault(id(real_load), make(real_load))


@pytest.fixture(autouse=True)
def _migration_tests_share_prepared_databases(request, monkeypatch):
    """In the migration test modules, serve a climb from an empty file out of a once-built copy.

    See `migration_templates`. `alembic.command.upgrade` is looked up at call time by every
    migration test, so patching the attribute reaches all of them.
    """
    if request.node.get_closest_marker("real_alembic_run") or not request.module.__name__.rsplit(
        ".", 1
    )[-1].startswith("test_migration"):
        yield
        return
    from alembic import command
    from alembic import util as alembic_util

    from .migration_templates import (
        caching_downgrade,
        caching_upgrade,
        copying_create_all,
        remembering_revision_files,
        without_fsync,
    )

    monkeypatch.setattr(
        alembic_util,
        "load_python_file",
        _revision_file_memo(alembic_util.load_python_file, remembering_revision_files),
    )
    from hub.db import sqlite_pragmas

    if hasattr(request.module, "_create_all_at"):
        monkeypatch.setattr(
            request.module,
            "_create_all_at",
            copying_create_all(
                request.module._create_all_at, request.getfixturevalue("_migration_template_dir")
            ),
        )

    monkeypatch.setattr(
        sqlite_pragmas, "apply_pragmas", without_fsync(sqlite_pragmas.apply_pragmas)
    )
    monkeypatch.setattr(
        command,
        "upgrade",
        caching_upgrade(command.upgrade, request.getfixturevalue("_migration_template_dir")),
    )
    monkeypatch.setattr(
        command,
        "downgrade",
        caching_downgrade(command.downgrade, request.getfixturevalue("_migration_template_dir")),
    )
    yield


@pytest.fixture(autouse=True)
def _no_real_worktree_provision(monkeypatch):
    """Every agent trigger calls worktrees.resolve_agent_workspace, which (for a
    writing agent) shells out to real `git worktree` commands against `Path.cwd()` —
    during this suite that's wherever `pytest` was invoked from, i.e. a real checkout,
    not a disposable fixture. Default to "no isolation" (return repo_root unchanged) so
    the suite never mutates real git state; `test_worktrees.py` and the dedicated
    integration tests in `test_agent_trigger.py`/`test_session_sync.py` restore the real
    function explicitly (via `monkeypatch.setattr`) against a `tmp_path` git repo instead.
    """
    import hub.worktrees as worktrees

    monkeypatch.setattr(
        worktrees, "resolve_agent_workspace", lambda repo_root, agent, config: repo_root
    )
    # A review turn resolves its workspace through `ensure_review_checkout` instead, which shells
    # out to `git worktree add --detach` — same hazard, same default. `test_review_checkout.py`
    # restores the real function against a `tmp_path` repository.
    monkeypatch.setattr(
        worktrees, "ensure_review_checkout", lambda repo_root, agent, sha: repo_root
    )
    # And a task-bound turn resolves through `ensure_task_worktree` — same hazard again. Stubbed
    # at that function rather than at `resolve_turn_workspace` deliberately: the resolver is what
    # decides *which* scheme a turn gets, so a test that restores the real
    # `resolve_agent_workspace` above still sees the real precedence, and only the git commands are
    # defaulted away. `test_turn_workspace.py` restores this against a `tmp_path` repository.
    monkeypatch.setattr(
        worktrees,
        "ensure_task_worktree",
        lambda repo_root, task_id, base, prerequisites=(), approved=(), names=None: repo_root,
    )
    # A checkpoint also reads the turn's own commits off its branch (`files_committed_between`,
    # F775): a `git log` through `subprocess.run`, which the checkpoint-generation tests replace
    # wholesale with a fake of the *generator* process, so that fake would answer git. Defaulted
    # to "no commits"; `test_checkpoint_record.py` restores the real function against a `tmp_path`
    # repository.
    monkeypatch.setattr(worktrees, "files_committed_between", lambda *a, **kw: [])


@pytest.fixture(autouse=True)
def _no_real_opencode(monkeypatch, tmp_path_factory):
    """No test reaches the machine's real OpenCode (`opencode-is-a-fourth-runner`, D6): the
    catalog, the launch verdict and the sign-ins route read the user's own OpenCode sign-ins by
    running OpenCode against the user's home. Defaulted to "OpenCode is not installed", with the
    Hub's OpenCode homes and the user's credential store under a temporary directory.
    `test_opencode_home.py` points `opencode_command` at a fake, or at the real binary in
    throwaway homes."""
    import hub.opencode_home as opencode_home

    base = tmp_path_factory.mktemp("opencode")
    monkeypatch.setattr(opencode_home, "opencode_command", lambda: None)
    monkeypatch.setattr(opencode_home, "opencode_root", lambda: base / "hub-opencode")
    monkeypatch.setattr(
        opencode_home, "user_credential_store", lambda: base / "user-data" / "opencode.db"
    )
    monkeypatch.setattr(opencode_home, "_user_memo", None)
    monkeypatch.setattr(opencode_home, "_install_memo", None)


@pytest.fixture(autouse=True)
def _default_project_workspace(monkeypatch, tmp_path):
    """Every agent-trigger, worktree, workspace-path, and session-sync endpoint now
    calls `project_workspace.resolve_project_workspace(session, project_id)` to root
    its filesystem operations in the project's real registered directory instead of
    the Hub process's `Path.cwd()`. The suite's bootstrap project (`proj-test`) is
    deliberately left unbound in the database by `init_db()` — `test_project_lifecycle.py`'s
    legacy-binding tests exercise binding it themselves via `ProjectLifecycleService`
    directly, bypassing this fixture entirely — so resolving it for real here would either
    break those tests or require every other test in the suite to explicitly register a
    directory just to trigger an agent.

    Default to resolving *any* project_id to this test's own disposable `tmp_path`,
    mirroring `_no_real_worktree_provision`'s "stub away the real thing by default"
    convention above. Tests exercising real, distinct project directories (worktrees,
    workspace paths, context materialization, session-sync worktree release) use the
    `bind_project_workspace` fixture below, which registers a real directory and
    restores the real resolver for that one test.
    """
    import hub.project_workspace as project_workspace

    async def _fake_resolve(session, project_id, *, hub_data_directory=None):
        del session, hub_data_directory
        return project_workspace.ProjectWorkspace(
            project_id=project_id, root=tmp_path, path_key=f"test:{project_id}"
        )

    monkeypatch.setattr(project_workspace, "resolve_project_workspace", _fake_resolve)


@pytest.fixture(autouse=True)
def _no_real_codex_model_cache(monkeypatch, tmp_path):
    """`model_catalog.py` now reads `$CODEX_HOME/models_cache.json` at runtime and offers
    exactly what it lists (`the-codex-models-offered-are-the-ones-its-cli-lists`, design D4).
    Without this fixture, this suite would assert against *this machine's* real cache — a
    0.146.0 install's three models, not the literal `CATALOG["codex"]` ten test files assert
    on (`gpt-6-sol` and similar) — and pass here for a reason that fails everywhere else, the
    same trap the `claude`-on-PATH memory records for a different tool.

    Points `_codex_cache_path` at a file under this test's own disposable `tmp_path` that does
    not exist, so every test sees the literal fallback unless it writes a cache of its own
    (`hub/tests/test_codex_models_from_the_cli_cache.py` does, per test). Also clears the
    module's success-only memo so an earlier test's cache reading cannot leak into this one.

    OpenCode's models are read from its own cache the same way (`opencode-is-a-fourth-runner`), so
    `_opencode_cache_path` is pointed at a missing file too, and every test sees its literal
    fallback (`hub/tests/test_opencode_catalog.py` writes caches of its own).
    """
    import hub.model_catalog as model_catalog

    monkeypatch.setattr(model_catalog, "_codex_cache_memo", None)
    monkeypatch.setattr(model_catalog, "_codex_cache_path", lambda: tmp_path / "models_cache.json")
    monkeypatch.setattr(model_catalog, "_opencode_cache_memo", None)
    monkeypatch.setattr(
        model_catalog, "_opencode_cache_path", lambda: tmp_path / "opencode-models.json"
    )


@pytest.fixture
def bind_project_workspace(monkeypatch):
    """Returns an async helper: `await bind_project_workspace(directory)`.

    Registers *directory* as the single unbound legacy project's (`proj-test`) real
    working directory through the same lifecycle path a genuine `agentweave` bare
    invocation uses, then restores the real `resolve_project_workspace` for the rest
    of this test — undoing `_default_project_workspace`'s fake above. Use this in place
    of the old `monkeypatch.chdir(repo)` pattern for any test whose real git repository
    must be what the Hub resolves as its project root.
    """
    import hub.project_workspace as project_workspace_module
    from hub.project_lifecycle import ProjectLifecycleService

    async def _bind(directory):
        async with async_session_factory() as session:
            project = await ProjectLifecycleService(session).open_existing(directory)
        monkeypatch.setattr(
            project_workspace_module, "resolve_project_workspace", _REAL_RESOLVE_PROJECT_WORKSPACE
        )
        return project

    return _bind


#: Files whose tests share no state with one another, so `--dist loadgroup` spreads them over every
#: worker instead of keeping each file whole on one. Measured 2026-10-24: `test_migrations.py`'s
#: tests add up to ~26 minutes under load (each replays the migration chain), and kept whole it was
#: the Hub suite's critical path however many workers ran. Every file in this set passes under
#: `-n 10 --dist load`, i.e. split and in any order. Add a file only after checking the same.
SPREAD_ACROSS_WORKERS = frozenset({"test_migrations.py"})


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):  # noqa: ANN001, ANN201
    """Group every test by its file for `--dist loadgroup`, except the files that may be spread.

    `--dist loadfile` keeps a file whole and in order because some files rely on an earlier test
    in the same file (test_scheduler.py, F264). `loadgroup` does the same for each group, and sends
    an ungrouped test wherever a worker is free, so this gives loadfile's guarantee to every file
    but the ones named above. Under any other `--dist` the marks change nothing.
    """
    del config
    for item in items:
        if item.path.name not in SPREAD_ACROSS_WORKERS:
            item.add_marker(pytest.mark.xdist_group(name=item.nodeid.split("::")[0]))


def pytest_sessionfinish(session, exitstatus):  # noqa: ANN001
    """Release the engine's connections, then delete the database this run created.

    Order matters on Windows: the temporary directory cannot be removed while the pool
    still holds the file open, and WAL adds `-wal` and `-shm` beside it. Disposing first
    is what makes the removal actually happen rather than fail silently into the
    `atexit` backstop registered at the top of this file.
    """
    # Teardown must never fail a green run, so every failure mode here is swallowed:
    # the `atexit` backstop and the operating system both clean up after us.
    with contextlib.suppress(Exception):
        asyncio.run(engine.dispose())
    shutil.rmtree(_TEST_DB_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def _no_real_copilot_probe(monkeypatch):
    """`CopilotProbe.verdict()` schedules a model-free ACP handshake with the real `copilot.exe`
    when its verdict is stale (`a-copilot-agent-runs-over-acp` D15). Every route that lists
    launchability now reaches it for `copilot` (`RUNNER_CLIS` includes it), so on a machine with
    Copilot installed the suite would spawn it. Off by default; the probe's own tests switch it
    back on and replace the handshake with a fake."""
    from hub.copilot_probe import CopilotProbe

    CopilotProbe.reset()
    monkeypatch.setattr(CopilotProbe, "refresh_enabled", False)
    yield
    CopilotProbe.reset()


@pytest.fixture(autouse=True)
def _vaults_stay_out_of_the_real_home(tmp_path_factory, monkeypatch):
    """A project's default private vault is `~/.agentweave/hub/vaults/<project id>`
    (`a-vault-the-operator-fills-with-text-and-agents-can-read` D3). The suite gets a temporary
    root instead, so no test reads or writes the operator's real private vaults."""
    from hub import vault

    root = tmp_path_factory.mktemp("vaults-root")
    monkeypatch.setattr(vault, "vaults_root", lambda: root)


@pytest.fixture(autouse=True)
def _copilot_homes_stay_out_of_the_real_home(tmp_path_factory, monkeypatch):
    """Binding or creating a Copilot agent writes its Hub-owned home
    (`a-copilot-agent-runs-over-acp` D4), which lives under `Path.home()`. A test that does not
    patch the home itself gets a temporary root instead, so the suite never writes into the
    operator's real `~/.agentweave`. A test that patches `Path.home` keeps its own layout.

    The same holds for the operator's own Copilot home, which F483's account pointer is read
    from: the suite never reads the real `~/.copilot` or the real `COPILOT_HOME`."""
    from pathlib import Path

    from hub import copilot_home

    real_home = Path.home()
    temporary = tmp_path_factory.mktemp("copilot-home-root")
    operator = tmp_path_factory.mktemp("operator-copilot-home")
    monkeypatch.delenv("COPILOT_HOME", raising=False)

    def _root() -> Path:
        home = Path.home()
        if home == real_home:
            return temporary
        return home / ".agentweave" / "hub" / "copilot-home"

    real_operator_home = copilot_home.operator_copilot_home

    def _operator_home() -> Path:
        if Path.home() == real_home and "COPILOT_HOME" not in os.environ:
            return operator
        return real_operator_home()

    monkeypatch.setattr(copilot_home, "copilot_home_root", _root)
    monkeypatch.setattr(copilot_home, "operator_copilot_home", _operator_home)


@pytest.fixture
def no_agent_cli_spawn():
    """For a test that fires a real trigger with `which` faked so the runner resolves, and does not
    care about the process. The spawn fails as the fake path (`/usr/bin/claude`) already did, but
    without a real `PtySession.spawn`: that would import the pty backend under the fake, which then
    keeps it for every later spawn in the worker (F530, guarded below)."""
    from unittest.mock import patch

    from hub.pty_runner import PtySession

    failure = FileNotFoundError("no agent CLI is spawned in this test (no_agent_cli_spawn)")
    with patch.object(PtySession, "spawn", side_effect=failure):
        yield


# F530. The pty backends bind `which` once, when first imported: `ptyprocess.ptyprocess` does
# `from .util import which`, `ptyprocess.util` does `from shutil import which`, and
# `winpty.ptyprocess` does `from shutil import which`. `PtySession.spawn` imports its backend lazily,
# so if the first spawn in a process happens while a test has `shutil.which` patched, the backend
# keeps that fake for the rest of the process, and every later spawn resolves `sys.executable`
# through it. Under xdist that is whichever test shares a worker with the leaker: CI saw `ptyprocess`
# exec `/usr/bin/claude` for `[sys.executable, "-c", ...]`. This check runs after every function
# fixture has been finalized, `monkeypatch` included, and fails the test that left `which` changed.
_REAL_WHICH = shutil.which
_PTY_BACKENDS = ("ptyprocess.util", "ptyprocess.ptyprocess", "winpty.ptyprocess")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    result = yield
    leaked = [
        module.__name__
        for module in (shutil, *(sys.modules.get(n) for n in _PTY_BACKENDS))
        if module is not None and getattr(module, "which", _REAL_WHICH) is not _REAL_WHICH
    ]
    if leaked:
        for name in leaked:
            sys.modules[name].which = _REAL_WHICH
        raise AssertionError(
            f"{item.nodeid} left `which` patched in {leaked}; a pty backend imported while it "
            "was patched keeps the fake for every later spawn in this process (F530)."
        )
    return result
