"""A project's history archive: where rows go before they leave the live database (`history-stays-bounded`).

D6: one SQLite file per project, `<folder>/<project_id>.history.db`, whose tables carry the live
tables' names and columns (FR-7), so a query written against the live table reads the archive
unchanged. `archive_schema` records, per table, the columns it follows and the migration revision
the live database was at when they were last brought into step. A column live has that the archive
lacks is added (`ADD COLUMN`, which changes no archived row); a column live lost, or one whose type
changed, stops the kind with `schema_out_of_step` rather than writing a row whose columns differ.

D5: the archive is written with the stdlib `sqlite3`, on a worker thread (`asyncio.to_thread`), in
WAL with `synchronous=FULL`, so its commit is durable before the live delete that depends on it.
`write_and_verify` inserts a batch by primary key (`INSERT OR IGNORE`: a row an interrupted pass
already archived is not added twice), re-reads every key and compares every column with the live
row, and commits. Only keys whose archived row is identical are returned as safe to delete; any
other is an `archive_conflict` (a reused rowid, or a span updated after an earlier pass archived
it), and the caller removes nothing of that kind.

paced-removal (FR-11, HSB-9): no durable archive commit runs inside the live write lock. On the
operator's copy, the archive's commit inside that lock, a sync of its WAL and every few batches
SQLite's autocheckpoint of its file, held the lock 0.3-2 s while every other writer waited. So a
batch is first `prearchive`d, committed durably before the live lock is taken; under the lock,
`write_and_verify` finds the rows already there and writes nothing, which syncs nothing, and only
compares. The archive opens with `wal_autocheckpoint=0`, and the pass calls `checkpoint` after
each batch, outside the lock.

D7: every failure is an `ArchiveStoppedError` with one of `STOP_REASONS`; the pass records it as the
kind's archive state and removes nothing of that kind, and the next pass tries again.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

STOP_REASONS = (
    "folder_missing",
    "not_writable",
    "disk_full",
    "schema_out_of_step",
    "archive_conflict",
    "archive_error",
)

SCHEMA_TABLE = "archive_schema"
#: The size the archive's WAL is truncated back to after a checkpoint that resets it.
JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024

#: (name, declared type, primary-key position) per column, as `PRAGMA table_info` gives them.
Columns = List[Tuple[str, str, int]]


class ArchiveStoppedError(Exception):
    """Archiving a kind cannot go on: `code` is one of `STOP_REASONS`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message

    @property
    def reason(self) -> str:
        """What the settings show: the code, then the message (D7)."""
        return f"{self.code}: {self.message}"


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


_INDEX_HEAD = re.compile(
    r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?", re.IGNORECASE
)


def archive_index_sql(statement: str) -> str:
    """A live index's `CREATE INDEX` SQL as the archive runs it: IF NOT EXISTS, not UNIQUE."""
    rewritten, count = _INDEX_HEAD.subn("CREATE INDEX IF NOT EXISTS ", statement, count=1)
    if not count:
        raise ValueError(f"not a CREATE INDEX statement: {statement[:80]}")
    return rewritten


def classify(exc: BaseException, folder: Optional[Path] = None) -> ArchiveStoppedError:
    """The stop reason an exception raised while opening or writing the archive stands for."""
    if isinstance(exc, ArchiveStoppedError):
        return exc
    message = str(exc) or type(exc).__name__
    lowered = message.lower()
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return ArchiveStoppedError("disk_full", message)
    if "disk is full" in lowered or "disk full" in lowered:
        return ArchiveStoppedError("disk_full", message)
    if folder is not None and not folder.exists():
        return ArchiveStoppedError("folder_missing", f"{folder} does not exist")
    if isinstance(exc, PermissionError) or any(
        part in lowered
        for part in ("readonly", "read-only", "unable to open", "permission", "access is denied")
    ):
        where = f" ({folder})" if folder is not None else ""
        return ArchiveStoppedError("not_writable", message + where)
    return ArchiveStoppedError("archive_error", message)


class Archive:
    """One open archive file. Every method is blocking: call it through `asyncio.to_thread`."""

    def __init__(self, path: Path, connection: sqlite3.Connection) -> None:
        self.path = path
        self.connection = connection
        self._lock = threading.Lock()

    # -- opening ---------------------------------------------------------------------------------

    @classmethod
    def open(cls, folder: Path, project_id: str, *, create_folder: bool) -> "Archive":
        """Open (creating if new) *project_id*'s archive in *folder*. The default folder is created
        when missing; a folder the user chose that is missing is `folder_missing`, since creating
        it again could write the archive somewhere the user no longer means (an unmounted drive)."""
        try:
            if not folder.exists():
                if not create_folder:
                    raise ArchiveStoppedError("folder_missing", f"{folder} does not exist")
                folder.mkdir(parents=True, exist_ok=True)
            if not folder.is_dir():
                raise ArchiveStoppedError("not_writable", f"{folder} is not a folder")
            path = folder / f"{project_id}.history.db"
            # SQLite opens a write-protected file read-only and creates its -wal and -shm with
            # that file's mode, which a read-only connection cannot remove: they would keep the
            # archive unwritable after the file itself is writable again. Refuse it unopened.
            for part in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
                if part.exists() and not os.access(part, os.W_OK):
                    raise ArchiveStoppedError("not_writable", f"{part} is not writable")
            connection = sqlite3.connect(
                str(path), timeout=30.0, isolation_level=None, check_same_thread=False
            )
        except ArchiveStoppedError:
            raise
        except Exception as exc:  # noqa: BLE001 -- classified for the settings screen
            raise classify(exc, folder) from exc
        archive = cls(path, connection)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute(f"PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}")
            connection.execute(
                f"CREATE TABLE IF NOT EXISTS {SCHEMA_TABLE} (table_name TEXT PRIMARY KEY, "
                "columns TEXT NOT NULL, alembic_revision TEXT, updated_at TEXT NOT NULL)"
            )
            # A write the archive must accept before any row is trusted to it: a read-only file
            # opens without complaint and fails only here.
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("COMMIT")
        except Exception as exc:  # noqa: BLE001
            archive.close()
            raise classify(exc, folder) from exc
        return archive

    def checkpoint(self) -> None:
        """Copy the archive's WAL into its file, outside the live write lock (the pass calls it
        after each batch's live commit). PASSIVE: it waits on nothing, and a frame it cannot copy
        now is copied by the next."""
        with self._lock:
            try:
                self.connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
            except Exception as exc:  # noqa: BLE001
                raise classify(exc, self.path.parent) from exc

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.connection.close()

    # -- the schema record (FR-7, D6) ------------------------------------------------------------

    def columns(self, table: str) -> Columns:
        rows = self.connection.execute(f"PRAGMA table_info({_quoted(table)})").fetchall()
        return [(str(r[1]), str(r[2] or ""), int(r[5] or 0)) for r in rows]

    def recorded(self, table: str) -> Optional[Tuple[List[str], Optional[str]]]:
        row = self.connection.execute(
            f"SELECT columns, alembic_revision FROM {SCHEMA_TABLE} WHERE table_name = ?", (table,)
        ).fetchone()
        if row is None:
            return None
        return list(json.loads(row[0])), row[1]

    def bring_into_step(self, table: str, live: Columns, revision: Optional[str]) -> None:
        """Make *table*'s archive columns the live ones, without changing an archived row: create
        it when new, add a column live gained, and stop on a column live lost or retyped."""
        with self._lock:
            try:
                self._bring_into_step(table, live, revision)
            except ArchiveStoppedError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise classify(exc, self.path.parent) from exc

    def _bring_into_step(self, table: str, live: Columns, revision: Optional[str]) -> None:
        archived = self.columns(table)
        connection = self.connection
        if not archived:
            keys = [name for name, _type, pk in sorted(live, key=lambda c: c[2]) if pk]
            definitions = [f"{_quoted(name)} {ctype}".strip() for name, ctype, _pk in live]
            definitions.append(f"PRIMARY KEY ({', '.join(_quoted(k) for k in keys)})")
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(f"CREATE TABLE {_quoted(table)} ({', '.join(definitions)})")
                self._record(table, [name for name, _t, _p in live], revision)
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            return
        live_types = {name: ctype.upper() for name, ctype, _pk in live}
        for name, ctype, _pk in archived:
            if name not in live_types:
                raise ArchiveStoppedError(
                    "schema_out_of_step",
                    f"{table}.{name} is in the archive and no longer in the live table",
                )
            if live_types[name] != ctype.upper():
                raise ArchiveStoppedError(
                    "schema_out_of_step",
                    f"{table}.{name} is {ctype or 'untyped'} in the archive and "
                    f"{live_types[name] or 'untyped'} in the live table",
                )
        have = {name for name, _t, _p in archived}
        missing = [(name, ctype) for name, ctype, _pk in live if name not in have]
        recorded = self.recorded(table)
        names = [name for name, _t, _p in archived] + [name for name, _t in missing]
        if not missing and recorded is not None and recorded == (names, revision):
            return
        connection.execute("BEGIN IMMEDIATE")
        try:
            for name, ctype in missing:
                connection.execute(
                    f"ALTER TABLE {_quoted(table)} ADD COLUMN {_quoted(name)} {ctype}".rstrip()
                )
            self._record(table, names, revision)
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise

    def bring_indexes_into_step(self, statements: Sequence[str]) -> None:
        """Create the live table's indexes in the archive (FR-7, D4), from their `sqlite_master`
        SQL, each with IF NOT EXISTS. Changes no archived row. An index is built on this
        thread, outside the live write lock, and is never UNIQUE here: the archive holds rows
        from different times, and a duplicate must not stop archiving."""
        with self._lock:
            try:
                for statement in statements:
                    self.connection.execute(archive_index_sql(statement))
            except Exception as exc:  # noqa: BLE001
                raise classify(exc, self.path.parent) from exc

    def _record(self, table: str, names: List[str], revision: Optional[str]) -> None:
        self.connection.execute(
            f"INSERT INTO {SCHEMA_TABLE} (table_name, columns, alembic_revision, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(table_name) DO UPDATE SET columns = excluded.columns, "
            "alembic_revision = excluded.alembic_revision, updated_at = excluded.updated_at",
            (table, json.dumps(names), revision, datetime.now(timezone.utc).isoformat()),
        )

    # -- a batch (FR-6, D5) ----------------------------------------------------------------------

    def prearchive(
        self, table: str, key: str, names: Sequence[str], rows: Sequence[Sequence[Any]]
    ) -> List[Any]:
        """Archive *rows* by primary key *key* and commit, before the live write lock is taken.
        A key the archive already holds is left as it is. Returns the keys this call inserted:
        the only archived copies `write_and_verify` may replace and `forget` may remove."""
        with self._lock:
            try:
                return self._prearchive(table, key, names, rows)
            except ArchiveStoppedError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise classify(exc, self.path.parent) from exc

    def write_and_verify(
        self,
        table: str,
        key: str,
        names: Sequence[str],
        rows: Sequence[Sequence[Any]],
        replace: Sequence[Any] = (),
    ) -> Tuple[List[Any], List[Any]]:
        """Archive *rows* (each in *names*' order) by primary key *key*, re-read them and commit.
        Returns (keys whose archived row equals the live one, keys that differ). A key in
        *replace* is one `prearchive` inserted from an earlier read of a row that has since
        changed: its copy is overwritten rather than compared."""
        with self._lock:
            try:
                return self._write_and_verify(table, key, names, rows, set(replace))
            except ArchiveStoppedError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise classify(exc, self.path.parent) from exc

    def forget(self, table: str, key: str, keys: Sequence[Any]) -> None:
        """Remove the copies `prearchive` inserted of rows that did not leave live after all."""
        if not keys:
            return
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                try:
                    for start in range(0, len(keys), 500):
                        chunk = list(keys[start : start + 500])
                        self.connection.execute(
                            f"DELETE FROM {_quoted(table)} WHERE {_quoted(key)} IN "
                            f"({', '.join('?' for _ in chunk)})",
                            chunk,
                        )
                    self.connection.execute("COMMIT")
                except BaseException:
                    with contextlib.suppress(Exception):
                        self.connection.execute("ROLLBACK")
                    raise
            except Exception as exc:  # noqa: BLE001
                raise classify(exc, self.path.parent) from exc

    def _archived(
        self, table: str, key: str, names: Sequence[str], keys: Sequence[Any]
    ) -> Dict[Any, Tuple[Any, ...]]:
        columns = ", ".join(_quoted(n) for n in names)
        at = list(names).index(key)
        archived: Dict[Any, Tuple[Any, ...]] = {}
        for start in range(0, len(keys), 500):
            chunk = list(keys[start : start + 500])
            found = self.connection.execute(
                f"SELECT {columns} FROM {_quoted(table)} WHERE {_quoted(key)} IN "
                f"({', '.join('?' for _ in chunk)})",
                chunk,
            ).fetchall()
            for row in found:
                archived[row[at]] = tuple(row)
        return archived

    def _prearchive(
        self, table: str, key: str, names: Sequence[str], rows: Sequence[Sequence[Any]]
    ) -> List[Any]:
        if not rows:
            return []
        connection = self.connection
        columns = ", ".join(_quoted(n) for n in names)
        marks = ", ".join("?" for _ in names)
        at = list(names).index(key)
        connection.execute("BEGIN IMMEDIATE")
        try:
            held = self._archived(table, key, names, [row[at] for row in rows])
            new = [tuple(row) for row in rows if row[at] not in held]
            connection.executemany(
                f"INSERT OR IGNORE INTO {_quoted(table)} ({columns}) VALUES ({marks})", new
            )
            connection.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(Exception):
                connection.execute("ROLLBACK")
            raise
        return [row[at] for row in new]

    def _write_and_verify(
        self,
        table: str,
        key: str,
        names: Sequence[str],
        rows: Sequence[Sequence[Any]],
        replace: set,
    ) -> Tuple[List[Any], List[Any]]:
        if not rows:
            return [], []
        connection = self.connection
        columns = ", ".join(_quoted(n) for n in names)
        marks = ", ".join("?" for _ in names)
        at = list(names).index(key)
        connection.execute("BEGIN IMMEDIATE")
        try:
            # Rows `prearchive` already holds write nothing here, and a commit that wrote nothing
            # syncs nothing: inside the live write lock this is a read (paced-removal, HSB-9).
            replacing = [tuple(row) for row in rows if row[at] in replace]
            if replacing:
                connection.executemany(
                    f"INSERT OR REPLACE INTO {_quoted(table)} ({columns}) VALUES ({marks})",
                    replacing,
                )
            connection.executemany(
                f"INSERT OR IGNORE INTO {_quoted(table)} ({columns}) VALUES ({marks})",
                [tuple(row) for row in rows if row[at] not in replace],
            )
            archived = self._archived(table, key, names, [row[at] for row in rows])
            matched: List[Any] = []
            differ: List[Any] = []
            for row in rows:
                if archived.get(row[at]) == tuple(row):
                    matched.append(row[at])
                else:
                    differ.append(row[at])
            connection.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(Exception):
                connection.execute("ROLLBACK")
            raise
        return matched, differ

    def keys(self, table: str, key: str) -> List[Any]:
        """Every key archived in *table* (tests and the drive)."""
        with self._lock:
            return [
                r[0]
                for r in self.connection.execute(f"SELECT {_quoted(key)} FROM {_quoted(table)}")
            ]
