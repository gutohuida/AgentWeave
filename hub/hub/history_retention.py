"""Each kind of history has a window and an action the user chooses (`history-stays-bounded`).

Four kinds of history grow without bound on the operator's database: trace spans, test results,
agent output and the event log. Each project has, per kind, a window in whole days and an action
for rows that leave it, `delete` or `archive` (FR-1). A project that chose nothing reads the kind's
default (FR-2, D2): the defaults live here, in code, and a NULL field of a `history_policies` row
means "the default", so changing one reaches every project that never chose.

This module owns the policy and the question "which rows would a pass remove": the settings
routes, the preview and the maintenance pass all ask it, so the preview's count is the pass's
(FR-14). A row's age is its own recorded moment (FR-3), and two kinds of row never leave: an
agent's `text` output lines, which checkpoints cite by id (FR-5), and each still-running test's
newest `TEST_FLOOR` results by id within its check, which flake rates read (FR-4).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from . import history_archive
from .db.engine import async_session_factory, engine
from .db.models import Base, HistoryPolicy, Project, UTCDateTime

logger = logging.getLogger(__name__)

KINDS: Tuple[str, ...] = ("traces", "test_results", "agent_output", "event_log")
ACTIONS: Tuple[str, ...] = ("delete", "archive")

#: Decided by the operator 2026-11-28 (D2), for new and existing projects alike.
DEFAULTS: Dict[str, Tuple[int, str]] = {
    "traces": (14, "archive"),
    "test_results": (14, "archive"),
    "agent_output": (90, "archive"),
    "event_log": (30, "delete"),
}

#: The range trace retention already accepted (`trace_retention.py`, FR-1).
MIN_WINDOW_DAYS = 1
MAX_WINDOW_DAYS = 3650

#: Each still-running test keeps its newest results by id, within its check: the number
#: `check_history.WINDOW_RUNS` reads for a flake rate.
TEST_FLOOR = 100


@dataclass(frozen=True)
class KindTable:
    table: str
    key: str
    age: str


TABLES: Dict[str, KindTable] = {
    "traces": KindTable("trace_spans", "span_id", "start_time"),
    "test_results": KindTable("test_history", "id", "recorded_at"),
    "agent_output": KindTable("agent_outputs", "id", "timestamp"),
    "event_log": KindTable("event_logs", "id", "timestamp"),
}


class PolicyRefusedError(ValueError):
    """A policy value the routes refuse: `code` is the contract's error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def check_kind(kind: str) -> str:
    if kind not in KINDS:
        raise PolicyRefusedError(
            "unknown_kind", f"{kind!r} is not a kind of history; one of {', '.join(KINDS)}"
        )
    return kind


def check_window(days: object) -> int:
    if (
        isinstance(days, bool)
        or not isinstance(days, int)
        or not MIN_WINDOW_DAYS <= days <= MAX_WINDOW_DAYS
    ):
        raise PolicyRefusedError(
            "window_out_of_range",
            f"A window is a whole number of days from {MIN_WINDOW_DAYS} to {MAX_WINDOW_DAYS}; "
            f"got {days!r}",
        )
    return days


def window_days(row: Optional[HistoryPolicy], kind: str) -> int:
    """The window *kind* keeps under *row*: its own, else the default."""
    if row is not None and row.window_days is not None:
        return int(row.window_days)
    return DEFAULTS[kind][0]


def action(row: Optional[HistoryPolicy], kind: str) -> str:
    """What happens to *kind*'s rows that leave the window under *row*: its own, else the default."""
    if row is not None and row.action is not None:
        return str(row.action)
    return DEFAULTS[kind][1]


#: What a pass stores for an archiving kind once it has written the kind's rows to the archive,
#: shown as `active` and `stopped` (`dashboards-can-include-archived-history`, FR-6): a dashboard
#: query reports a missing archive file only for a kind its archive was written for. NULL (and
#: plain `stopped`) is a kind whose archive was never written.
WRITTEN = "written"
STOPPED_WRITTEN = "stopped_written"


def stopped(row: Optional[HistoryPolicy]) -> bool:
    return row is not None and row.archive_state in ("stopped", STOPPED_WRITTEN)


def archive_written(row: Optional[HistoryPolicy]) -> bool:
    """Whether a pass has written this kind's rows to the project's current archive."""
    return row is not None and row.archive_state in (WRITTEN, STOPPED_WRITTEN)


def archive_state(row: Optional[HistoryPolicy], kind: str) -> Tuple[str, Optional[str]]:
    """`unused` while the kind deletes; else what the last pass recorded, `active` before one."""
    if action(row, kind) == "delete":
        return "unused", None
    if stopped(row):
        assert row is not None
        return "stopped", row.archive_stopped_reason
    return "active", None


async def policies(db: AsyncSession, project_id: str) -> Dict[str, Optional[HistoryPolicy]]:
    """Every kind's stored row for *project_id* (None where it has none)."""
    rows = (
        (await db.execute(select(HistoryPolicy).where(HistoryPolicy.project_id == project_id)))
        .scalars()
        .all()
    )
    found = {row.kind: row for row in rows}
    return {kind: found.get(kind) for kind in KINDS}


async def policy_row(db: AsyncSession, project_id: str, kind: str) -> HistoryPolicy:
    """*project_id*'s row for *kind*, added to *db* (uncommitted) when it has none."""
    row = await db.get(HistoryPolicy, (project_id, kind))
    if row is None:
        row = HistoryPolicy(project_id=project_id, kind=kind)
        db.add(row)
    return row


async def windows(
    db: AsyncSession, kind: str, project_ids: List[str]
) -> Dict[str, Tuple[int, str]]:
    """For each of *project_ids*, the (window, action) it keeps *kind* under."""
    rows = await db.execute(
        select(HistoryPolicy).where(
            HistoryPolicy.kind == kind, HistoryPolicy.project_id.in_(project_ids)
        )
    )
    found = {row.project_id: row for row in rows.scalars()}
    return {
        project_id: (window_days(found.get(project_id), kind), action(found.get(project_id), kind))
        for project_id in project_ids
    }


def cutoff(days: int, now: Optional[datetime] = None) -> datetime:
    return (now or datetime.now(timezone.utc)) - timedelta(days=days)


def candidates_sql(kind: str) -> str:
    """A SELECT of the primary keys of *kind*'s rows a pass would remove, with the parameters
    `:project_id` and `:cutoff`. The settings preview counts it, and the pass removes from it, so
    the two cannot disagree (FR-14)."""
    spec = TABLES[check_kind(kind)]
    if kind == "test_results":
        # The floor (FR-4, D3): for each (check, test) with a result newer than the cutoff, the
        # 100th-newest id, read from `ix_test_history_test`; only its ids below it may leave. A
        # test with nothing newer than the cutoff has no floor, and all its old results may leave.
        # Two halves, each driven by an index: the floors are computed once per running test and
        # the join walks from them (a join from each old row to the floors scanned all ~12,000
        # floors per row on the operator's copy and did not finish in 10 minutes); the rest are
        # found by `NOT IN` the running set, which SQLite answers from an ephemeral index.
        return (
            "WITH running AS MATERIALIZED ("
            " SELECT DISTINCT check_name, test_id FROM test_history"
            " WHERE project_id = :project_id AND recorded_at >= :cutoff"
            "), floors AS MATERIALIZED ("
            " SELECT r.check_name, r.test_id, ("
            "  SELECT f.id FROM test_history f"
            "  WHERE f.project_id = :project_id AND f.check_name = r.check_name"
            "  AND f.test_id = r.test_id ORDER BY f.id DESC LIMIT 1 OFFSET "
            f"{TEST_FLOOR - 1}"
            " ) AS floor_id FROM running r"
            ") "
            # Pinned: left to itself the planner walks `ix_test_history_project_recorded` once
            # per floor instead, which is the same unbounded scan.
            "SELECT t.id FROM floors fl CROSS JOIN test_history t INDEXED BY ix_test_history_test"
            " WHERE t.project_id = :project_id AND t.check_name = fl.check_name"
            " AND t.test_id = fl.test_id AND t.id < fl.floor_id AND t.recorded_at < :cutoff"
            " UNION ALL "
            "SELECT t.id FROM test_history t"
            " WHERE t.project_id = :project_id AND t.recorded_at < :cutoff"
            " AND (t.check_name, t.test_id) NOT IN (SELECT check_name, test_id FROM running)"
        )
    where = f"project_id = :project_id AND {spec.age} < :cutoff"
    if kind == "agent_output":
        # Text lines stay (FR-5): checkpoints cite them by id. A NULL kind is not text.
        where += " AND (kind IS NULL OR kind != 'text')"
    return f"SELECT {spec.key} FROM {spec.table} WHERE {where}"


def _bound(sql: str):
    return text(sql).bindparams(bindparam("cutoff", type_=UTCDateTime()))


def _row_length_sql(kind: str) -> str:
    """The summed length of one row's columns, as SQL over the kind's table aliased `t`."""
    table = Base.metadata.tables[TABLES[kind].table]
    return " + ".join(f"coalesce(length(t.{column.name}), 0)" for column in table.columns)


#: Rows sampled for an average row size (D3).
SIZE_SAMPLE = 1000


async def preview(
    db: AsyncSession, project_id: str, kind: str, days: int, now: Optional[datetime] = None
) -> dict:
    """How many live rows of *kind* a pass at a window of *days* would remove now, exactly, and
    about how many MB (the row count times the average size of up to `SIZE_SAMPLE` of them)."""
    check_kind(kind)
    check_window(days)
    params = {"project_id": project_id, "cutoff": cutoff(days, now)}
    candidates = candidates_sql(kind)
    spec = TABLES[kind]
    rows = int(
        (await db.execute(_bound(f"SELECT count(*) FROM ({candidates})"), params)).scalar() or 0
    )
    approx_bytes = 0
    if rows:
        average = (
            await db.execute(
                _bound(
                    f"SELECT avg({_row_length_sql(kind)}) FROM {spec.table} t "
                    f"WHERE t.{spec.key} IN ({candidates} LIMIT {SIZE_SAMPLE})"
                ),
                params,
            )
        ).scalar()
        approx_bytes = int(rows * float(average or 0))
    return {"kind": kind, "window_days": days, "rows": rows, "approx_mb": megabytes(approx_bytes)}


def megabytes(n_bytes: Optional[int]) -> Optional[float]:
    if n_bytes is None:
        return None
    return round(n_bytes / (1024 * 1024), 2)


# --- The archive's place (D6, D8) ----------------------------------------------------------------


async def database_file(db: AsyncSession) -> Optional[Path]:
    """The file the Hub's engine has open, or None for a database that is not a file."""
    if db.bind.dialect.name != "sqlite":
        return None
    rows = (await db.execute(text("PRAGMA database_list"))).fetchall()
    for row in rows:
        if row[1] == "main" and row[2]:
            return Path(row[2])
    return None


async def archive_folder(db: AsyncSession, project: Project) -> Tuple[Optional[Path], bool]:
    """The folder *project*'s archive is written in, and whether it is the default one."""
    if project.history_archive_folder:
        return Path(project.history_archive_folder), False
    live = await database_file(db)
    return (live.parent / "archives" if live is not None else None), True


def archive_path(folder: Optional[Path], project_id: str) -> Optional[Path]:
    return folder / f"{project_id}.history.db" if folder is not None else None


async def archive_body(db: AsyncSession, project: Project) -> dict:
    folder, is_default = await archive_folder(db, project)
    path = archive_path(folder, project.id)
    size: Optional[int] = None
    exists = False
    if path is not None:
        try:
            size = os.stat(path).st_size
            exists = True
        except OSError:
            size = None
    return {
        "path": str(path) if path is not None else None,
        "folder": str(folder) if folder is not None else None,
        "folder_default": is_default,
        "exists": exists,
        "size_mb": megabytes(size) if exists else None,
        "previous_path": project.history_archive_previous,
    }


class FolderRefusedError(Exception):
    """A chosen archive folder the Hub cannot use; `code` is the contract's 422 code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _check_folder(raw: str) -> Path:
    """Create *raw* if missing and probe a write in it, or refuse saying why (D8)."""
    from .project_workspace import ProjectPathError, _is_within, configured_workspace_root

    text_value = raw.strip()
    if not text_value or "\x00" in text_value:
        raise FolderRefusedError("archive_folder_unwritable", "The archive folder is empty")
    folder = Path(text_value).expanduser()
    if not folder.is_absolute():
        raise FolderRefusedError(
            "archive_folder_unwritable", f"{text_value} is not an absolute path"
        )
    try:
        root = configured_workspace_root()
    except ProjectPathError as exc:
        raise FolderRefusedError("archive_folder_not_visible", str(exc)) from exc
    if root is not None and not _is_within(folder.resolve(strict=False), root):
        raise FolderRefusedError(
            "archive_folder_not_visible",
            f"{folder} is not beneath the Hub's workspace root {root}; mount the folder there "
            "(AW_WORKSPACE_ROOT) first",
        )
    probe = folder / f".aw-probe-{uuid.uuid4().hex}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"probe")
    except OSError as exc:
        raise FolderRefusedError(
            "archive_folder_unwritable", f"The Hub cannot write in {folder}: {exc}"
        ) from exc
    finally:
        with contextlib.suppress(OSError):
            probe.unlink()
    return folder


async def choose_archive_folder(
    db: AsyncSession, project: Project, raw: Optional[str]
) -> Optional[str]:
    """Point *project*'s next archived rows at *raw* (null: the default). Returns the warning.

    The previous archive file stays where it is, unchanged; its path is remembered so the
    settings can name it.
    """
    new_folder = _check_folder(raw) if raw is not None else None
    old_folder, _ = await archive_folder(db, project)
    old_path = archive_path(old_folder, project.id)
    stored = str(new_folder) if new_folder is not None else None
    project.history_archive_folder = stored
    new_now, _ = await archive_folder(db, project)
    new_path = archive_path(new_now, project.id)
    warning: Optional[str] = None
    if old_path is not None and new_path != old_path:
        project.history_archive_previous = str(old_path)
        # Nothing has been written to the new folder's archive yet (FR-6 of
        # `dashboards-can-include-archived-history`): its absence is not a missing archive.
        for row in (await policies(db, project.id)).values():
            if row is not None and row.archive_state in (WRITTEN, "active"):
                row.archive_state = None
            elif row is not None and row.archive_state == STOPPED_WRITTEN:
                row.archive_state = "stopped"
        warning = (
            f"The previous archive at {old_path} stays where it is and is no longer written to; "
            "new rows go to a new archive in the new folder."
        )
    await db.commit()
    return warning


def kind_body(kind: str, row: Optional[HistoryPolicy]) -> dict:
    """One kind's `HistoryKind` (the contract): its policy, and the figures the last pass stored."""
    state, reason = archive_state(row, kind)
    return {
        "kind": kind,
        "window_days": window_days(row, kind),
        "window_days_default": DEFAULTS[kind][0],
        "window_days_chosen": bool(row is not None and row.window_days is not None),
        "action": action(row, kind),
        "action_default": DEFAULTS[kind][1],
        "action_chosen": bool(row is not None and row.action is not None),
        "rows": row.measured_rows if row is not None else None,
        "approx_mb": megabytes(row.measured_bytes) if row is not None else None,
        "oldest_at": row.oldest_at.isoformat() if row is not None and row.oldest_at else None,
        "measured_at": (
            row.measured_at.isoformat() if row is not None and row.measured_at else None
        ),
        "archive_state": state,
        "archive_stopped_reason": reason,
    }


async def settings_body(db: AsyncSession, project: Project) -> dict:
    """`GET /history/settings`: stored figures only, never a count (FR-12's 1 s budget)."""
    stored = await policies(db, project.id)
    return {
        "kinds": [kind_body(kind, stored[kind]) for kind in KINDS],
        "archive": await archive_body(db, project),
    }


# --- The maintenance pass (D3, D5, D7) -----------------------------------------------------------
#
# Once an hour (`db_maintenance`), for each project and each kind, the rows `candidates_sql` would
# select leave the live database, deleted or archived per the kind's action. Candidates are found
# by reads outside any write lock (under WAL a read blocks no writer). An archived kind's batch is
# read and archived durably first, still outside it. Each batch then takes the write lock
# (`BEGIN IMMEDIATE`), re-reads its rows in full under the same conditions, verifies them against
# the archive (archive only), deletes them and commits: holding the lock from that re-read to the
# delete is what lets nothing change between the archived copy and the deleted row (D5, FR-6).
#
# paced-removal (FR-11): each batch is sized from the last one's cost, to hold the write lock about
# `LOCK_TARGET_SECONDS` and to keep its checkpoints, after the lock is let go, about
# `CHECKPOINT_TARGET_SECONDS` (at most doubling, within `BATCH_MIN`..`BATCH_MAX`), and the size a
# kind reached is where its next pass starts (`_batch_sizes`), so a pass does not open with a batch
# sized for nothing. After each batch the pass sleeps at least as long as the batch cost
# (`pause_after`), so every other writer gets the lock within one batch's hold and the disk at
# least half the time. Database work runs on the driver's thread, and the archive's on
# `asyncio.to_thread`, never on the event loop.
#
# Measured on the operator's copy under the backlog drive (HSB-9): a batch's hold is mostly its
# two durable commits, 20-100 ms. What made other writers wait seconds was disk work beside them:
# the archive's durable commit inside the hold (0.3-0.75 s, 2 s with its autocheckpoint; now
# before the lock is taken, `_Removal._batch`), and the live file's checkpoint after it, whose sync of the 2.7 GB file took up to 8.9 s while a writer
# holding the lock waited on its own commit's sync behind it (a 7.7 s wait for the lock). A
# checkpoint costs about what its batch dirtied, so a slow one shrinks the next batch and lengthens
# the pause. The lock target is half the median hold of a 500-row batch there (54 ms), because a
# hold's outliers ran 4x its median, and a writer's busy handler retries at 178, 228 and then
# 328 ms: a hold past about 228 ms is a wait past the 250 ms budget.

BATCH_START = 50
BATCH_MIN = 10
BATCH_MAX = 250
LOCK_TARGET_SECONDS = 0.050
CHECKPOINT_TARGET_SECONDS = 0.100
PAUSE_SECONDS = 0.05
PAUSE_PER_COST = 1.0

#: The batch size each kind last reached, the next pass's first batch.
_batch_sizes: Dict[str, int] = {}


def next_batch(batch: int, held: float, flushed: float = 0.0) -> int:
    """The batch after one of *batch* rows that held the write lock *held* seconds and whose
    checkpoints, after the lock was let go, took *flushed* seconds."""
    ideal = batch * 2
    if held > 0:
        ideal = min(ideal, int(batch * LOCK_TARGET_SECONDS / held))
    if flushed > 0:
        ideal = min(ideal, int(batch * CHECKPOINT_TARGET_SECONDS / flushed))
    return max(BATCH_MIN, min(BATCH_MAX, ideal))


def pause_after(cost: float) -> float:
    """How long the pass sleeps after a batch that cost *cost* seconds of disk work, its hold and
    its checkpoints: at least as long, so the pass has at most half the disk's time whatever the
    disk's speed, and every other writer's commit and the reads' pages get the rest."""
    return max(PAUSE_SECONDS, cost * PAUSE_PER_COST)


#: Test seams, each awaited with the kind and a batch's keys: after the batch's candidates are read
#: and before the write lock is taken, and after the archive committed it and before the live delete.
_before_batch: Optional[Callable[[str, List[Any]], Awaitable[None]]] = None
_after_archive_commit: Optional[Callable[[str, List[Any]], Awaitable[None]]] = None
#: Called after each batch with what it cost, for drives: `kind`, `rows`, `at` (perf_counter at its
#: end), `hold`, `archive` (the archive's write, verify and commit, inside the hold) and
#: `checkpoint`, each in seconds.
_on_batch: Optional[Callable[[Dict[str, Any]], None]] = None

_FLOORS_SQL = (
    "WITH running AS MATERIALIZED ("
    " SELECT DISTINCT check_name, test_id FROM test_history"
    " WHERE project_id = :project_id AND recorded_at >= :cutoff"
    ") SELECT r.check_name, r.test_id, ("
    "  SELECT f.id FROM test_history f"
    "  WHERE f.project_id = :project_id AND f.check_name = r.check_name"
    "  AND f.test_id = r.test_id ORDER BY f.id DESC LIMIT 1 OFFSET "
    f"{TEST_FLOOR - 1}"
    " ) AS floor_id FROM running r"
)


def _live_where(kind: str, alias: str = "", by_key: bool = False) -> str:
    """What a row must still meet to leave: `candidates_sql`'s conditions less the test floor,
    which `_TestPager` applies.

    *by_key* is for a read of named keys under the write lock: each term is written `+column`,
    which SQLite never answers from an index, so the read is a primary-key lookup per key. Left
    plain, the planner read a batch of test results by `ix_test_history_project_recorded` and
    walked the project's every old result for it: 300 ms of write lock for 10 rows on the
    operator's copy (HSB-9)."""
    spec = TABLES[kind]
    a = ("+" if by_key else "") + (f"{alias}." if alias else "")
    where = f"{a}project_id = :project_id AND {a}{spec.age} < :cutoff"
    if kind == "agent_output":
        where += f" AND ({a}kind IS NULL OR {a}kind != 'text')"
    return where


def reread_sql(kind: str, names: List[str]) -> str:
    """A batch's re-read under the write lock: the rows of `:keys` that may still leave."""
    spec = TABLES[kind]
    columns = ", ".join(f't."{name}"' for name in names)
    return (
        f"SELECT {columns} FROM {spec.table} t WHERE t.{spec.key} IN :keys"
        f" AND {_live_where(kind, 't', by_key=True)}"
    )


#: The groups of the test results recorded since the pass last looked, read under the write lock
#: and added to the floors as held (a NULL floor) unless they have one. Written `+project_id` so it
#: is a range of the rowid, not a walk of the project's every result by an index that leads with
#: project_id (300 ms of write lock on the operator's copy, HSB-9).
NEW_RESULTS_SQL = (
    "SELECT DISTINCT check_name, test_id, NULL FROM test_history"
    " WHERE id > :seen AND +project_id = :project_id"
)


class _Pager:
    """The next keys of a kind's candidates, read outside the write lock."""

    def __init__(self, kind: str, project_id: str, cut: datetime, names: List[str]) -> None:
        self.kind = kind
        self.names = names
        self.params: Dict[str, Any] = {"project_id": project_id, "cutoff": cut}
        self.after: Optional[Tuple[Any, Any]] = None

    async def start(self, conn: AsyncConnection) -> None:
        return None

    async def finish(self, conn: AsyncConnection) -> None:
        """Undo what `start` left on the connection, which goes back to the pool."""
        return None

    async def next(self, conn: AsyncConnection, n: int) -> List[Any]:
        spec = TABLES[self.kind]
        # A keyset over the (project_id, age) index, so rows that stay (old text lines) are read
        # once per pass, not once per batch.
        sql = (
            f"SELECT {spec.key}, {spec.age}, rowid FROM {spec.table} WHERE {_live_where(self.kind)}"
        )
        params = dict(self.params)
        if self.after is not None:
            sql += f" AND ({spec.age}, rowid) > (:after_age, :after_rowid)"
            params["after_age"], params["after_rowid"] = self.after
        sql += f" ORDER BY {spec.age}, rowid LIMIT {n}"
        rows = (await conn.execute(_bound(sql), params)).fetchall()
        if rows:
            self.after = (rows[-1][1], rows[-1][2])
        return [r[0] for r in rows]

    async def revalidate(self, conn: AsyncConnection, rows: List[tuple]) -> List[tuple]:
        """Under the write lock: the batch's re-read rows that may still leave."""
        return rows


class _TracePager(_Pager):
    """traces' candidates. `trace_spans` has no (project_id, start_time) index, and a plain LIMIT
    re-read the spans already passed over on every batch (measured on the operator's copy: about
    220 spans a second). `ix_trace_spans_project_operation` is (project_id, operation,
    start_time): one keyset per operation walks it in order, each span read once per pass."""

    def __init__(self, kind: str, project_id: str, cut: datetime, names: List[str]) -> None:
        super().__init__(kind, project_id, cut, names)
        self.operations: List[str] = []

    async def start(self, conn: AsyncConnection) -> None:
        rows = await conn.execute(
            text("SELECT DISTINCT operation FROM trace_spans WHERE project_id = :project_id"),
            self.params,
        )
        self.operations = sorted(str(r[0]) for r in rows.fetchall())

    async def next(self, conn: AsyncConnection, n: int) -> List[Any]:
        while self.operations:
            sql = (
                "SELECT span_id, start_time, rowid FROM trace_spans"
                " INDEXED BY ix_trace_spans_project_operation"
                f" WHERE {_live_where(self.kind)} AND operation = :operation"
            )
            params = {**self.params, "operation": self.operations[0]}
            if self.after is not None:
                sql += " AND (start_time, rowid) > (:after_age, :after_rowid)"
                params["after_age"], params["after_rowid"] = self.after
            sql += f" ORDER BY start_time, rowid LIMIT {n}"
            rows = (await conn.execute(_bound(sql), params)).fetchall()
            if rows:
                self.after = (rows[-1][1], rows[-1][2])
                return [r[0] for r in rows]
            self.operations.pop(0)
            self.after = None
        return []


#: The pass's floors, in the connection's temporary schema (`_TestPager`).
FLOORS_TABLE = "temp.aw_history_floors"


class _TestPager(_Pager):
    """test_results' candidates (FR-4): each (check, test) with a result inside the window keeps its
    newest `TEST_FLOOR` by id. The floors are read once per pass. A result recorded since can only
    move a test's floor up, so the pass's floor stays safe, except for a test that had nothing
    inside the window then and has now: its rows are held for this pass. No id at or above the
    pass's starting maximum leaves, so a freed rowid is never reused under a row the pass has not
    seen (ids are rowids, D5).

    The floors, held tests included, live only in a table of the connection's own temporary
    schema, `FLOORS_TABLE`, written and read in SQL on the driver's thread. Read into Python, the
    ~12,700 floors of the operator's copy were turned into rows and parameters on the event loop
    at every pass's start, a stall of 40-90 ms each time (HSB-9); and applying them in Python read
    every old result, the ~1.28 M that stay as well as those that leave."""

    def __init__(self, kind: str, project_id: str, cut: datetime, names: List[str]) -> None:
        super().__init__(kind, project_id, cut, names)
        self.ceiling = 0
        self.seen = 0

    async def start(self, conn: AsyncConnection) -> None:
        self.ceiling = int(
            (
                await conn.execute(
                    text("SELECT max(id) FROM test_history WHERE project_id = :project_id"),
                    self.params,
                )
            ).scalar()
            or 0
        )
        self.seen = self.ceiling
        # A temporary table is the connection's own: writing it takes no lock on the live file.
        await conn.exec_driver_sql(f"DROP TABLE IF EXISTS {FLOORS_TABLE}")
        await conn.exec_driver_sql(
            f"CREATE TABLE {FLOORS_TABLE} (check_name TEXT NOT NULL, test_id TEXT NOT NULL,"
            " floor_id INTEGER, PRIMARY KEY (check_name, test_id))"
        )
        await conn.execute(
            _bound(f"INSERT INTO {FLOORS_TABLE} SELECT * FROM ({_FLOORS_SQL})"), self.params
        )
        await conn.commit()

    async def finish(self, conn: AsyncConnection) -> None:
        await conn.rollback()
        await conn.exec_driver_sql(f"DROP TABLE IF EXISTS {FLOORS_TABLE}")

    async def next(self, conn: AsyncConnection, n: int) -> List[Any]:
        # Under the ceiling, and of a test with no floor or below its floor (a NULL floor, a
        # running test with fewer than `TEST_FLOOR` results or a held test, never compares
        # below). The rows that stay are walked by SQLite, never read into Python.
        sql = (
            "SELECT t.id, t.recorded_at FROM test_history t"
            " INDEXED BY ix_test_history_project_recorded"
            f" LEFT JOIN {FLOORS_TABLE} f"
            " ON f.check_name = t.check_name AND f.test_id = t.test_id"
            f" WHERE {_live_where(self.kind, 't')} AND t.id < :ceiling"
            " AND (f.check_name IS NULL OR t.id < f.floor_id)"
        )
        params = {**self.params, "ceiling": self.ceiling}
        if self.after is not None:
            sql += " AND (t.recorded_at, t.id) > (:after_age, :after_rowid)"
            params["after_age"], params["after_rowid"] = self.after
        sql += f" ORDER BY t.recorded_at, t.id LIMIT {n}"
        rows = (await conn.execute(_bound(sql), params)).fetchall()
        if rows:
            self.after = (rows[-1][1], rows[-1][0])
        return [r[0] for r in rows]

    async def revalidate(self, conn: AsyncConnection, rows: List[tuple]) -> List[tuple]:
        if not rows:
            return rows
        params = {"project_id": self.params["project_id"], "seen": self.seen}
        newest = (
            await conn.execute(
                text(
                    "SELECT max(id) FROM test_history WHERE id > :seen AND +project_id = :project_id"
                ),
                params,
            )
        ).scalar()
        if newest is not None:
            # Committed with the batch: from now on a held test's rows are not candidates.
            await conn.execute(
                text(f"INSERT OR IGNORE INTO {FLOORS_TABLE} {NEW_RESULTS_SQL}"), params
            )
            self.seen = int(newest)
        key_at = self.names.index("id")
        leaving = text(
            f"SELECT t.id FROM test_history t LEFT JOIN {FLOORS_TABLE} f"
            " ON f.check_name = t.check_name AND f.test_id = t.test_id"
            " WHERE t.id IN :keys AND t.id < :ceiling"
            " AND (f.check_name IS NULL OR t.id < f.floor_id)"
        ).bindparams(bindparam("keys", expanding=True))
        ids = {
            int(r[0])
            for r in (
                await conn.execute(
                    leaving, {"keys": [row[key_at] for row in rows], "ceiling": self.ceiling}
                )
            ).fetchall()
        }
        return [row for row in rows if int(row[key_at]) in ids]


async def _live_columns(conn: AsyncConnection, table: str) -> history_archive.Columns:
    rows = (await conn.exec_driver_sql(f"PRAGMA table_info({table})")).fetchall()
    return [(str(r[1]), str(r[2] or ""), int(r[5] or 0)) for r in rows]


async def _revision(conn: AsyncConnection) -> Optional[str]:
    """The live database's migration revision, recorded with each archived table (D6)."""
    present = (
        await conn.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'alembic_version'"
        )
    ).scalar()
    if not present:
        return None
    return (await conn.exec_driver_sql("SELECT version_num FROM alembic_version")).scalar()


class _Removal:
    """One kind of one project, through one pass."""

    def __init__(
        self,
        project_id: str,
        kind: str,
        cut: datetime,
        opener: Optional[Callable[[], history_archive.Archive]],
    ) -> None:
        self.project_id = project_id
        self.kind = kind
        self.cut = cut
        #: Opens the archive (on a worker thread), or None when the kind deletes. The archive is
        #: opened at the first batch, so a pass with nothing to remove creates no file.
        self.opener = opener
        self.archive: Optional[history_archive.Archive] = None
        self.spec = TABLES[kind]
        self.removed = 0
        self.batches = 0
        self.batch = _batch_sizes.get(kind, BATCH_START)
        self.longest_hold = 0.0
        self.longest_checkpoint = 0.0
        #: How long the last batch's archive write, verify and commit took, inside its hold.
        self.last_archive = 0.0

    async def run(self) -> None:
        async with engine.connect() as conn:
            columns = await _live_columns(conn, self.spec.table)
            names = [name for name, _t, _p in columns]
            pagers = {"test_results": _TestPager, "traces": _TracePager}
            pager = pagers.get(self.kind, _Pager)(self.kind, self.project_id, self.cut, names)
            sqlite = conn.dialect.name == "sqlite"
            autocheckpoint = 0
            if sqlite:
                # What the connection was opened with, restored after: 0 on the Hub's own
                # connections, whose checkpoints are `sqlite_pragmas.Checkpointer`'s (HSB-10).
                autocheckpoint = int(
                    (await conn.exec_driver_sql("PRAGMA wal_autocheckpoint")).scalar() or 0
                )
                # The pass checkpoints the WAL it writes itself, after each batch's lock is let
                # go, rather than in whichever commit crosses the autocheckpoint: in its own
                # commit, a checkpoint read as a write-lock hold of up to 8.8 s on the operator's
                # copy, and in another writer's it is that writer's wait (HSB-9).
                await conn.exec_driver_sql("PRAGMA wal_autocheckpoint=0")
            try:
                await pager.start(conn)
                await conn.rollback()  # end each read: a read held open pins the WAL file
                while True:
                    keys = await pager.next(conn, self.batch)
                    await conn.rollback()
                    if not keys:
                        return
                    if self.opener is not None and self.archive is None:
                        await self.open(conn, columns)
                    if _before_batch is not None:
                        await _before_batch(self.kind, keys)
                    held = await self._batch(conn, pager, keys)
                    self.batches += 1
                    self.longest_hold = max(self.longest_hold, held)
                    # Both checkpoints run after the lock is let go: the archive's, which its
                    # commit no longer runs (`history_archive`), and the live file's.
                    started = time.perf_counter()
                    if self.archive is not None:
                        await asyncio.to_thread(self.archive.checkpoint)
                    if sqlite:
                        await conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)")
                    checkpoint = time.perf_counter() - started
                    self.longest_checkpoint = max(self.longest_checkpoint, checkpoint)
                    self.batch = _batch_sizes[self.kind] = next_batch(len(keys), held, checkpoint)
                    if _on_batch is not None:
                        _on_batch(
                            {
                                "kind": self.kind,
                                "rows": len(keys),
                                "at": time.perf_counter(),
                                "hold": held,
                                "archive": self.last_archive,
                                "checkpoint": checkpoint,
                            }
                        )
                    await asyncio.sleep(pause_after(held + checkpoint))
            finally:
                # The connection goes back to the pool: every other holder checkpoints, and has
                # no floors table. One that cannot be reset is not returned to it.
                try:
                    await conn.rollback()
                    await pager.finish(conn)
                    if sqlite:
                        await conn.exec_driver_sql(f"PRAGMA wal_autocheckpoint={autocheckpoint}")
                except Exception:  # noqa: BLE001 -- the pass's own error is the one raised
                    with contextlib.suppress(Exception):
                        await conn.invalidate()

    async def open(self, conn: AsyncConnection, columns: history_archive.Columns) -> None:
        """Open the archive and bring the kind's table into step with the live one (FR-7)."""
        assert self.opener is not None
        revision = await _revision(conn)
        indexes = [
            str(r[0])
            for r in (
                await conn.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? "
                    "AND sql IS NOT NULL ORDER BY name",
                    (self.spec.table,),
                )
            ).fetchall()
        ]
        await conn.rollback()
        self.archive = await asyncio.to_thread(self.opener)
        await asyncio.to_thread(self.archive.bring_into_step, self.spec.table, columns, revision)
        # The live table's indexes, built on the archive's thread with no live lock held (D4).
        await asyncio.to_thread(self.archive.bring_indexes_into_step, indexes)

    async def _batch(self, conn: AsyncConnection, pager: _Pager, keys: List[Any]) -> float:
        """Archive, verify and delete one batch. Returns how long it held the write lock.

        The archive's durable write comes first, outside the live write lock (`prearchive`):
        its commit's sync took up to 0.75 s on the operator's copy, and inside the lock every
        other writer waited it out (HSB-9). The lock is then taken, the rows re-read, and only
        a row whose archived copy is identical to it is deleted (FR-6, D5): the comparison and
        the delete are under one lock, so nothing changes in between. A row that changed since
        it was pre-archived has the copy this batch inserted replaced, inside the lock; a
        pre-archived row that does not leave has that copy removed again after it."""
        spec = self.spec
        key_at = pager.names.index(spec.key)
        read = text(reread_sql(self.kind, pager.names)).bindparams(
            bindparam("keys", expanding=True), bindparam("cutoff", type_=UTCDateTime())
        )
        remove = text(f"DELETE FROM {spec.table} WHERE {spec.key} IN :keys").bindparams(
            bindparam("keys", expanding=True)
        )
        self.last_archive = 0.0
        before: Dict[Any, tuple] = {}
        inserted: List[Any] = []
        if self.archive is not None:
            found = await conn.execute(read, {**pager.params, "keys": list(keys)})
            before = {row[key_at]: row for row in (tuple(r) for r in found.fetchall())}
            await conn.rollback()
            if before:
                inserted = await asyncio.to_thread(
                    self.archive.prearchive,
                    spec.table,
                    spec.key,
                    pager.names,
                    list(before.values()),
                )
        await conn.exec_driver_sql("BEGIN IMMEDIATE")
        locked = time.perf_counter()
        try:
            found = await conn.execute(read, {**pager.params, "keys": list(keys)})
            rows = await pager.revalidate(conn, [tuple(r) for r in found.fetchall()])
            leaving = [row[key_at] for row in rows]
            if self.archive is not None and rows:
                ours = set(inserted)
                changed = [
                    row[key_at]
                    for row in rows
                    if row[key_at] in ours and before[row[key_at]] != row
                ]
                archiving = time.perf_counter()
                matched, differ = await asyncio.to_thread(
                    self.archive.write_and_verify, spec.table, spec.key, pager.names, rows, changed
                )
                self.last_archive = time.perf_counter() - archiving
                if _after_archive_commit is not None:
                    await _after_archive_commit(self.kind, matched)
                if differ:
                    raise history_archive.ArchiveStoppedError(
                        "archive_conflict",
                        f"{spec.table} {spec.key}={differ[0]!r} is in {self.archive.path} with "
                        "content that differs from the live row",
                    )
                leaving = matched
            if leaving:
                await conn.execute(remove, {"keys": leaving})
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        held = time.perf_counter() - locked
        self.removed += len(leaving)
        if self.archive is not None:
            gone = set(leaving)
            stayed = [k for k in inserted if k not in gone]
            if stayed:
                # Still live (a held test's result, or a row that no longer meets the window):
                # its copy goes, so the archive holds only rows that left. A row deleted by
                # someone else meanwhile keeps its copy, as it was live when archived.
                live = text(f"SELECT {spec.key} FROM {spec.table} WHERE {spec.key} IN :keys")
                present = await conn.execute(
                    live.bindparams(bindparam("keys", expanding=True)), {"keys": stayed}
                )
                still = [r[0] for r in present.fetchall()]
                await conn.rollback()
                await asyncio.to_thread(self.archive.forget, spec.table, spec.key, still)
        return held


def _conflict_unresolved(row: Optional[HistoryPolicy], path: Path) -> bool:
    """An archive_conflict stays until the user resolves it (D7), for example by choosing another
    archive folder: while the archive it named is the one written, the kind stays stopped."""
    if row is None or not stopped(row):
        return False
    reason = row.archive_stopped_reason or ""
    return reason.startswith("archive_conflict") and str(path) in reason


async def _measure(project_id: str, kind: str) -> Tuple[int, int, Optional[datetime]]:
    """The kind's live rows, approximate bytes (rows times the average of a `SIZE_SAMPLE`-row
    sample) and oldest row, stored for the settings screen (FR-12)."""
    spec = TABLES[kind]
    table = Base.metadata.tables[spec.table]
    params = {"project_id": project_id}
    async with async_session_factory() as db:
        count = text(f"SELECT count(*) FROM {spec.table} WHERE project_id = :project_id")
        rows = int((await db.execute(count, params)).scalar() or 0)
        average = 0.0
        if rows:
            sample = text(
                f"SELECT avg(n) FROM (SELECT {_row_length_sql(kind)} AS n FROM {spec.table} t "
                f"WHERE t.project_id = :project_id LIMIT {SIZE_SAMPLE})"
            )
            average = float((await db.execute(sample, params)).scalar() or 0)
        oldest = (
            await db.execute(
                select(func.min(table.c[spec.age])).where(table.c.project_id == project_id)
            )
        ).scalar()
    return rows, int(rows * average), oldest


async def _record(
    project_id: str,
    kind: str,
    state: str,
    reason: Optional[str],
    figures: Tuple[int, int, Optional[datetime]],
    now: datetime,
) -> None:
    async with async_session_factory() as db:
        row = await policy_row(db, project_id, kind)
        row.archive_state = state
        row.archive_stopped_reason = reason
        row.measured_rows, row.measured_bytes, row.oldest_at = figures
        row.measured_at = now
        await db.commit()


def _recorded_state(
    state: str,
    row: Optional[HistoryPolicy],
    removal: Optional["_Removal"],
    path: Optional[Path],
) -> Optional[str]:
    """What a pass stores as the kind's archive state (see `WRITTEN`). Written once is written
    until the folder changes: a file that goes missing afterwards is what a dashboard query
    reports, so a later pass never forgets it. A plain `active` or `stopped` was stored by a pass
    from before this rule, whether or not it wrote; it is read once as written when its file is
    there, and as never written when not."""
    stored = row.archive_state if row is not None else None
    written = (
        archive_written(row)
        or (removal is not None and removal.archive is not None)
        or (stored in ("active", "stopped") and path is not None and path.exists())
    )
    if state == "active":
        return WRITTEN if written else None
    if state == "stopped":
        return STOPPED_WRITTEN if written else "stopped"
    return state


async def sweep_kind(project: Project, kind: str, now: datetime) -> dict:
    """One pass of *kind* for *project*: remove what left its window, then record the archive
    state and the figures the settings show. An archive that cannot be written stops the kind and
    removes nothing of it (FR-8); the next pass tries again."""
    async with async_session_factory() as db:
        row = await db.get(HistoryPolicy, (project.id, kind))
        days, chosen = window_days(row, kind), action(row, kind)
        folder, is_default = (None, True)
        if chosen == "archive":
            folder, is_default = await archive_folder(db, project)
    cut = cutoff(days, now)
    report: dict = {"window_days": days, "action": chosen, "cutoff": cut, "removed": 0}
    state: str = "unused" if chosen == "delete" else "active"
    reason: Optional[str] = None
    removal: Optional[_Removal] = None
    path: Optional[Path] = None
    try:
        opener: Optional[Callable[[], history_archive.Archive]] = None
        if chosen == "archive":
            path = archive_path(folder, project.id)
            if folder is None or path is None:
                raise history_archive.ArchiveStoppedError(
                    "archive_error", "the live database is not a file an archive can sit beside"
                )
            if _conflict_unresolved(row, path):
                assert row is not None and row.archive_stopped_reason
                raise history_archive.ArchiveStoppedError(
                    "archive_conflict", row.archive_stopped_reason.split(": ", 1)[-1]
                )
            opener = functools.partial(
                history_archive.Archive.open, folder, project.id, create_folder=is_default
            )
        removal = _Removal(project.id, kind, cut, opener)
        try:
            if opener is not None and stopped(row):
                # A stopped kind is checked again even with nothing to remove, so its state
                # turns active on the first pass after the cause is gone (FR-8).
                async with engine.connect() as conn:
                    await removal.open(conn, await _live_columns(conn, TABLES[kind].table))
            await removal.run()
        finally:
            report.update(
                removed=removal.removed,
                batches=removal.batches,
                longest_hold_ms=round(removal.longest_hold * 1000, 1),
                longest_checkpoint_ms=round(removal.longest_checkpoint * 1000, 1),
            )
    except history_archive.ArchiveStoppedError as stop:
        state, reason = "stopped", stop.reason
        report["stopped"] = stop.reason
        logger.warning("Archiving %s of %s stopped: %s", kind, project.id, stop.reason)
    finally:
        if removal is not None and removal.archive is not None:
            await asyncio.to_thread(removal.archive.close)
    if report["removed"]:
        logger.info(
            "History retention: %s %d %s row(s) of %s older than %d days",
            "archived" if chosen == "archive" else "deleted",
            report["removed"],
            kind,
            project.id,
            days,
        )
    await _record(
        project.id,
        kind,
        _recorded_state(state, row, removal, path),
        reason,
        await _measure(project.id, kind),
        now,
    )
    report["archive_state"] = state
    return report


async def sweep(
    now: Optional[datetime] = None, kinds: Sequence[str] = KINDS
) -> Dict[str, Dict[str, dict]]:
    """One retention pass over every project and each kind in *kinds*. Returns, per project and
    kind, its window, action, cutoff, rows removed and archive state. A kind's failure is logged
    and stops no other; the next pass tries again."""
    now = now or datetime.now(timezone.utc)
    async with async_session_factory() as db:
        projects = list((await db.execute(select(Project).order_by(Project.id))).scalars())
    report: Dict[str, Dict[str, dict]] = {}
    for project in projects:
        for kind in kinds:
            try:
                report.setdefault(project.id, {})[kind] = await sweep_kind(project, kind, now)
            except Exception as exc:  # noqa: BLE001 -- the next pass tries again
                logger.warning(
                    "History retention of %s for %s failed (retried next pass): %s",
                    kind,
                    project.id,
                    exc,
                    exc_info=True,
                )
    return report
