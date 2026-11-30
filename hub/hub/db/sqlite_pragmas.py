"""The journal every SQLite connection the Hub opens runs in (`the-database-stays-fast-as-history-grows`).

D1: WAL with `synchronous=FULL` and a bounded WAL file. Measured on a 97MB copy of the operator's
database: a commit costs 0.76ms at p50 instead of the rollback journal's 10.8ms, and with a writer
committing flat out four readers of `/agents` saw p90 398ms instead of 3,493ms -- under a rollback
journal one writer's commit locks every reader out, under WAL readers keep reading the last
committed snapshot. `FULL`, not `NORMAL`: in WAL `NORMAL` may lose the last commits on power loss
and showed a 1.2s checkpoint stall; `FULL` keeps an acknowledged commit durable.

D2: when WAL cannot be set -- a database on a network share, a medium without shared memory, a
URI opened `nolock` -- SQLite answers `PRAGMA journal_mode=WAL` with the journal it keeps (or
raises). The connection is used anyway: an unusable Hub is worse than a slower one, and the
startup line (`hub/hub/main.py`) names the journal the database actually runs in.

`journal_mode` is a property of the file, so the first connection converts a rollback-journal
database and every later one finds it already WAL. `synchronous` and `journal_size_limit` are
per connection, which is why this runs on every connect rather than once.

D4: a page cache of `PAGE_CACHE_KIB` per connection, not SQLite's default of about 2 MB. On a copy
of the operator's 3 GB database (2026-11-30, interleaved runs of the hot reads) the time spent in
SQLite fell by about a fifth on overview and spec defects, two fifths on project builds and three
fifths on a build's tasks at 24 MB; the ledger needs 64 MB before it gains. The cache is per
connection, so its ceiling is the pool full (`engine.SQLITE_POOL_SIZE` + `SQLITE_POOL_OVERFLOW`, 40):
the operator set 1 GB for that on a 24 GB work VDI, and 24 MB is the largest size within it.
Rejected: `temp_store=MEMORY`, which measured no gain and moves a dashboard query's sort into RAM;
and `mmap_size`, because on Windows a file another connection has mapped cannot be truncated, which
a compaction of the live database must do.

Under WAL a backup is SQLite's backup API or `VACUUM INTO`, never a copy of the `.db` file: the
newest commits may still be in `agentweave.db-wal` (D3, `.claude/reference/hubs.md`).

Checkpoints run off the write path (`history-stays-bounded` FR-11, HSB-10). SQLite's default runs a
checkpoint inside whichever commit takes the WAL past 1000 pages, and on a copy of the operator's
2.7 GB database that commit -- an agent's output line, a check run's results -- took 250 ms to
10 s with nothing else writing. So every connection opened here sets `wal_autocheckpoint=0`, and
one background thread (`Checkpointer`) checkpoints each such file instead, on its own short-lived
connection. A PASSIVE checkpoint takes no lock a writer waits on, and never runs on the event loop.
It runs at every poll, not once a batch has gathered: its sync of the main file is what
concurrent commits wait behind on the disk, and on the same copy a checkpoint gathering 5 s of
writes took up to 2.5 s and slowed the commits beside it as much, where one per poll takes
10-110 ms.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import event
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

#: The size the WAL file is truncated back to after a checkpoint that resets it. SQLite's default
#: (-1) never shrinks it, so one burst would leave its high-water mark on disk for good.
JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024

#: Each connection's page cache, in KiB (D4).
PAGE_CACHE_KIB = 24 * 1024


def apply_pragmas(dbapi_connection: Any) -> Optional[str]:
    """Ask for WAL, full sync, the WAL bound and the page cache on one fresh connection; return the
    journal mode SQLite answered with (None if the request raised). Never raises for a refused WAL
    (D2)."""
    cursor = dbapi_connection.cursor()
    try:
        mode: Optional[str] = None
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            row = cursor.fetchone()
            mode = str(row[0]).lower() if row else None
        except Exception as exc:  # noqa: BLE001 -- D2: a refused WAL leaves the journal it has
            logger.debug("PRAGMA journal_mode=WAL was refused: %s", exc)
        cursor.execute("PRAGMA synchronous=FULL")
        cursor.execute(f"PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}")
        cursor.execute(f"PRAGMA cache_size=-{PAGE_CACHE_KIB}")
        if mode == "wal":
            path = _database_file(cursor)
            if path is not None:
                cursor.execute("PRAGMA wal_autocheckpoint=0")
                checkpointer.watch(path)
        return mode
    finally:
        cursor.close()


def _database_file(cursor: Any) -> Optional[str]:
    """The file the connection's main database is, or None for an in-memory or temporary one."""
    cursor.execute("PRAGMA database_list")
    for row in cursor.fetchall():
        if row[1] == "main":
            return os.path.abspath(row[2]) if row[2] else None
    return None


#: The WAL size from which the checkpointer checkpoints: SQLite's own autocheckpoint threshold,
#: 1000 pages of the default 4 KiB. Below it a database is left to SQLite's checkpoint at close.
CHECKPOINT_AT_BYTES = 1000 * 4096
#: How often the checkpointer looks at each WAL file: a `stat`, then a checkpoint once past it.
CHECKPOINT_POLL_SECONDS = 0.5


class Checkpointer:
    """Checkpoints the WAL of every database file the Hub's connections opened, on one daemon
    thread, at each poll its WAL file is past `CHECKPOINT_AT_BYTES`. A WAL file keeps its size
    after a checkpoint, so once past it this is every poll: a PASSIVE checkpoint with no new frames
    copies and syncs nothing (1.7 ms on the operator's copy), and one with new frames copies only
    those. A file that no longer exists is forgotten, and no connection is held between
    checkpoints, so a database file can always be removed."""

    def __init__(self) -> None:
        #: Each watched file, with what its last checkpoint answered: (frames in the WAL, frames
        #: checkpointed), both counted from the WAL's last restart.
        self._files: Dict[str, Optional[Tuple[int, int]]] = {}
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        #: Checkpoints that copied frames, as a count (for tests and drives).
        self.checkpoints = 0

    def watch(self, path: str) -> None:
        with self._lock:
            self._files.setdefault(path, None)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="aw-wal-checkpointer", daemon=True
                )
                self._thread.start()

    def watching(self) -> List[str]:
        with self._lock:
            return list(self._files)

    def _run(self) -> None:
        stop = threading.Event()
        while not stop.wait(CHECKPOINT_POLL_SECONDS):
            for path in self.watching():
                try:
                    self.check(path)
                except Exception as exc:  # noqa: BLE001 -- the next poll tries again
                    logger.debug("checkpointing %s failed: %s", path, exc)

    def check(self, path: str) -> bool:
        """Checkpoint *path* if its WAL file is past the threshold; True when that copied frames
        into the main file."""
        if not os.path.exists(path):
            with self._lock:
                self._files.pop(path, None)
            return False
        try:
            if os.path.getsize(path + "-wal") < CHECKPOINT_AT_BYTES:
                return False
        except OSError:
            return False
        connection = sqlite3.connect(path, timeout=1.0)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            ((_busy, frames, copied),) = connection.execute(
                "PRAGMA wal_checkpoint(PASSIVE)"
            ).fetchall()
        finally:
            connection.close()
        with self._lock:
            last = self._files.get(path)
            if path in self._files:
                self._files[path] = (frames, copied)
        if copied <= 0 or last == (frames, copied):
            return False
        self.checkpoints += 1
        return True


checkpointer = Checkpointer()


def _on_connect(dbapi_connection: Any, connection_record: Any) -> None:
    apply_pragmas(dbapi_connection)


def install(sync_engine: Engine) -> None:
    """Run `apply_pragmas` on every connection *sync_engine* opens. No-op for other databases."""
    if sync_engine.dialect.name != "sqlite":
        return
    if not event.contains(sync_engine, "connect", _on_connect):
        event.listen(sync_engine, "connect", _on_connect)
