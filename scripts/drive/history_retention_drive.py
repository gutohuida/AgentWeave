"""Acceptance drive for `history-stays-bounded` (Tier 2: it deletes history).

Runs the history retention pass on a COPY of the operator's database, in a scratch Hub in this
process, with a 10 ms loop-lag sampler beside it, and prints one PASS/FAIL line per invariant of
the spec's criteria:

- `drive-retention-on-operator-copy` (FR-6, default run): the criterion's short windows (test
  results 3 days, agent output 7, traces 7, all archive; event log 7, delete) are set through
  `PUT /history/settings/{kind}` with `confirm_removal`. Primary keys, row content hashes, flake
  rates and every checkpoint citation's recall are snapshotted. One pass runs in a second Hub
  process on the copy and is killed (TerminateProcess) once the archive has received rows; this
  process then disposes its engine, as a restarted Hub would hold no connection, and runs
  `history_retention.sweep` until a pass changes nothing. The after-state is compared with the
  snapshot.
- `backlog-no-stall` (FR-11, `--backlog`): test results at 1 day, so the first pass meets the
  copy's >1 M old results, while the drive replays the dashboard's 24-request poll burst every
  10 s and writes an agent output line and a check run's results every second, timing each write.
- `freed-space-reused-on-copy` (FR-16, `--reuse`): after a pass that removed rows, new history
  totalling 90% of the freelist's bytes is written through the Hub's own write paths
  (`output_recording.record_agent_output`, `check_history.record`); the file must not grow.

It also times `GET /history/settings` (FR-12's 1 s budget) and the migration to this checkout's
head, which builds `ix_test_history_project_recorded` (H2).

Safety, by construction (the pattern of `perf_loop_lag.py`):

- The source is opened read-only and copied with SQLite's backup API into the scratch directory;
  the Hub only ever opens that copy. The operator's live database is refused as a source, and the
  copy may not be written outside the scratch directory.
- Every project in the copy is unbound from its directory and the copy's jobs, loops, queued input
  and running runs are disabled, so nothing in it can start work or run git against a checkout.
- No socket is opened: requests go through `httpx.ASGITransport`, and the app's lifespan is never
  entered (no scheduler, no maintenance loop). Nothing contacts :8000 or :8010.
- The archive is wherever the Hub puts it by default: beside the engine's database file, which is
  the scratch copy. A settings answer naming an archive outside the scratch directory stops the
  drive.

    py -3.11 scripts/drive/history_retention_drive.py --source <backup copy>
    py -3.11 scripts/drive/history_retention_drive.py --source <backup copy> --backlog
    py -3.11 scripts/drive/history_retention_drive.py --source <backup copy> --reuse
    py -3.11 scripts/drive/history_retention_drive.py --source <live db> --check-guard

Each invocation takes its own fresh copy. Exit status 0 when every check passes, 1 otherwise. The
last lines are one `check <criterion>: reached=... failed_at_assertion=...` line per criterion run.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve()
REPO = HERE.parents[2]
LIVE_DB = (Path.home() / ".agentweave" / "hub" / "data" / "agentweave.db").resolve()
PROJECT = "proj-d85a82bf4216"
OPERATOR_KEY = "aw_live_" + "retainhb" * 4
STALL_LIMIT_MS = 100.0
SAMPLE = 0.010
WRITE_WAIT_LIMIT_MS = 250.0
LOCK_PROBE_SECONDS = 0.1
BURST_LIMIT_MS = 600.0  # hub-responsiveness-under-agent-load: 24 requests, each within 600 ms
SETTINGS_LIMIT_MS = 1000.0  # FR-12
INDEX = "ix_test_history_project_recorded"

# The four kinds of history: table, primary key, age column (D3), and the spec's kind name.
TABLES: Dict[str, Tuple[str, str, str]] = {
    "traces": ("trace_spans", "span_id", "start_time"),
    "test_results": ("test_history", "id", "recorded_at"),
    "agent_output": ("agent_outputs", "id", "timestamp"),
    "event_log": ("event_logs", "id", "timestamp"),
}
# drive-retention-on-operator-copy's windows: (days, action).
MAIN_WINDOWS = {
    "test_results": (3, "archive"),
    "agent_output": (7, "archive"),
    "traces": (7, "archive"),
    "event_log": (7, "delete"),
}
BACKLOG_WINDOWS = {"test_results": (1, "archive")}
FLOOR = 100  # check_history.WINDOW_RUNS: each still-running test keeps its newest 100 by id
TS_FORMAT = "%Y-%m-%d %H:%M:%S.%f"  # how UTCDateTime is stored on SQLite


def stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(tzinfo=None).strftime(TS_FORMAT)


# ---------------------------------------------------------------------------------------------
# Scratch setup (before any `hub` import: the engine binds DATABASE_URL at import time)
# ---------------------------------------------------------------------------------------------


def inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def copy_database(source: Path, target: Path, scratch: Path) -> None:
    if source.resolve() == LIVE_DB:
        raise SystemExit(
            f"refusing to use the live operator database {LIVE_DB} as a source: take a "
            "backup-API copy of it first and pass that copy"
        )
    if not inside(target, scratch):
        raise SystemExit(f"refusing to write the copy outside the scratch directory: {target}")
    if not source.exists():
        raise SystemExit(f"no such source database: {source}")
    for suffix in ("", "-wal", "-shm"):
        Path(str(target) + suffix).unlink(missing_ok=True)
    src = sqlite3.connect(f"file:{source.resolve().as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


_MIGRATE = """
import asyncio, sqlite3, sys, time
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory
import hub.db.engine as e
script = ScriptDirectory.from_config(Config(str(Path(e.__file__).parent.parent / "alembic.ini")))
head = script.get_current_head()
conn = sqlite3.connect(sys.argv[1])
have = conn.execute("select version_num from alembic_version").fetchone()[0]
conn.close()
try:
    script.get_revision(have)
except Exception:
    print("UNKNOWN", have, head)
    sys.exit(3)
t = time.perf_counter()
asyncio.run(e._run_alembic_upgrade())
took = time.perf_counter() - t
now = sqlite3.connect(sys.argv[1]).execute("select version_num from alembic_version").fetchone()[0]
print("MIGRATED", have, now, head, f"{took:.2f}")
sys.exit(0 if now == head else 1)
"""


def migrate_to_head(db: Path) -> Tuple[str, str, float]:
    """Upgrade the copy to this checkout's head, as a Hub does when it starts, in a child process
    (so this one's engine is not bound before DATABASE_URL names the copy). Returns the revision
    the copy had, the one it has now, and the seconds the upgrade took."""
    env = dict(os.environ, DATABASE_URL="sqlite+aiosqlite:///" + db.resolve().as_posix())
    result = subprocess.run(
        [sys.executable, "-c", _MIGRATE, str(db)],
        cwd=str(REPO / "hub"),
        env=env,
        capture_output=True,
        text=True,
    )
    lines = result.stdout.splitlines()
    if result.returncode == 3:
        _, have, head = [ln for ln in lines if ln.startswith("UNKNOWN")][-1].split()
        raise SystemExit(
            f"the copy is at migration {have}, which this checkout (head {head}) does not know: "
            "take the copy from a database this checkout's Hub could open"
        )
    if result.returncode:
        raise SystemExit(
            "could not migrate the copy:\n" + result.stdout[-600:] + result.stderr[-600:]
        )
    _, have, now, _head, took = [ln for ln in lines if ln.startswith("MIGRATED")][-1].split()
    return have, now, float(took)


def disable_background_work(db_path: Path) -> None:
    now = datetime.now(timezone.utc).isoformat(sep=" ")
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute("update ai_jobs set enabled = 0")
        connection.execute("update manager_jobs set enabled = 0")
        connection.execute(
            "update inbound_queue_entries set state = 'withdrawn', withdrawn_at = ? "
            "where state = 'queued'",
            (now,),
        )
        connection.execute(
            "update runs set status = 'failed' where status in ('running', 'pending')"
        )
        connection.execute("delete from apscheduler_jobs")
        connection.execute(
            "update projects set working_directory = null, path_key = null, checks = null, "
            "directory_state = 'unbound'"
        )
        connection.execute(
            "insert or ignore into operator_credentials (id, label, revoked, created_at) "
            "values (?, 'history retention drive', 0, ?)",
            (OPERATOR_KEY, now),
        )
        connection.commit()
    finally:
        connection.close()


# ---------------------------------------------------------------------------------------------
# Measurement
# ---------------------------------------------------------------------------------------------


class Probe:
    """Samples the loop every 10 ms; a stall is how late a sample woke."""

    def __init__(self) -> None:
        self.worst = 0.0
        self.samples = 0
        self._on = True
        self._task: Optional[asyncio.Task] = None

    async def _run(self) -> None:
        while self._on:
            started = time.perf_counter()
            await asyncio.sleep(SAMPLE)
            late = time.perf_counter() - started - SAMPLE
            self.samples += 1
            self.worst = max(self.worst, late)

    async def __aenter__(self) -> "Probe":
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0.03)
        self.worst = 0.0
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await asyncio.sleep(0.03)
        self._on = False
        if self._task is not None:
            await self._task


class LockWaits:
    """How long a writer waits for the live database's write lock, measured directly: a thread of
    its own with its own connection takes `BEGIN IMMEDIATE` every `LOCK_PROBE_SECONDS` and rolls
    straight back. Unlike a whole write, nothing of the writer's own commit is in the figure."""

    def __init__(self, db: Path) -> None:
        self.db = db
        self.waits: List[Tuple[float, float]] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _run(self) -> None:
        connection = sqlite3.connect(str(self.db), timeout=60, isolation_level=None)
        try:
            while not self._stop.wait(LOCK_PROBE_SECONDS):
                started = time.perf_counter()
                connection.execute("BEGIN IMMEDIATE")
                got = time.perf_counter()
                connection.execute("ROLLBACK")
                self.waits.append((got, got - started))
        finally:
            connection.close()

    def __enter__(self) -> "LockWaits":
        self._thread = threading.Thread(target=self._run, name="lock-wait-probe", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()

    @property
    def worst(self) -> float:
        return max((w for _at, w in self.waits), default=0.0)


RESULTS: List[Dict[str, Any]] = []


def check(criterion: str, name: str, ok: bool, detail: str) -> bool:
    RESULTS.append({"criterion": criterion, "check": name, "ok": ok, "detail": detail})
    print(f"  [{'PASS' if ok else 'FAIL'}] {criterion:34s} {name:44s} {detail}", flush=True)
    return ok


def info(text: str) -> None:
    print(f"  [INFO] {text}", flush=True)


def rowhash(*values: Any) -> bytes:
    digest = hashlib.blake2b(digest_size=16)
    for value in values:
        digest.update(type(value).__name__.encode())
        digest.update(repr(value).encode("utf-8", "surrogatepass"))
        digest.update(b"\x1f")
    return digest.digest()


def open_copy(db: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(db), timeout=60)
    connection.create_function("rowhash", -1, rowhash, deterministic=True)
    return connection


def columns_of(connection: sqlite3.Connection, table: str, schema: str = "main") -> List[str]:
    return [row[1] for row in connection.execute(f"pragma {schema}.table_info({table})")]


def quoted(names: List[str], alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return ", ".join(f'{prefix}"{name}"' for name in names)


# ---------------------------------------------------------------------------------------------
# The drive
# ---------------------------------------------------------------------------------------------


class Drive:
    def __init__(self, db: Path, scratch: Path) -> None:
        from hub.db.engine import async_session_factory, engine
        from hub.main import app

        self.db = db
        self.scratch = scratch
        self.app = app
        self.engine = engine
        self.sessions = async_session_factory
        self.snapshot = scratch / "snapshot.db"
        self.projects = self._projects()
        self.agent, self.conversation = self._agent()
        try:
            from hub import history_retention  # type: ignore[attr-defined]

            self.retention: Any = history_retention
            self.retention_error = ""
        except Exception as exc:  # noqa: BLE001 -- the drive reports it, it does not stop
            self.retention = None
            self.retention_error = f"{type(exc).__name__}: {exc}"

    # -- setup -------------------------------------------------------------------------------

    def _projects(self) -> List[str]:
        connection = sqlite3.connect(str(self.db))
        try:
            return [row[0] for row in connection.execute("select id from projects order by id")]
        finally:
            connection.close()

    def _agent(self) -> Tuple[str, Optional[str]]:
        connection = sqlite3.connect(str(self.db))
        try:
            row = connection.execute(
                "select agent, id from conversations where project_id = ? and lifecycle = 'open' "
                "order by created_at desc limit 1",
                (PROJECT,),
            ).fetchone()
            if row:
                return row[0], row[1]
            row = connection.execute(
                "select name from agents where project_id = ? limit 1", (PROJECT,)
            ).fetchone()
            if not row:
                raise SystemExit(f"the copy has no agent in {PROJECT}")
            return row[0], None
        finally:
            connection.close()

    def client(self):  # noqa: ANN201
        import httpx

        # httpx's ASGITransport asks sniffio, on every request, whether it runs under trio. Not
        # installed, that is a failed import each time: a search of every sys.path entry, run on
        # the event loop. While a pass keeps the disk busy those stats took 100-200 ms, the worst
        # stalls of the backlog drive (HSB-9), and the Hub served over a socket never makes them.
        try:
            import sniffio  # noqa: F401
        except ImportError:
            sys.modules["sniffio"] = None  # type: ignore[assignment] -- the import now fails at once

        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://history-drive.invalid",
            headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
            timeout=300,
        )

    @staticmethod
    def prefix(project_id: str) -> str:
        return f"/api/v1/projects/{project_id}"

    def default_archive(self, project_id: str) -> Path:
        # D6: <directory of the engine's database file>/archives/<project_id>.history.db
        return self.db.parent / "archives" / f"{project_id}.history.db"

    async def archive_paths(self) -> Dict[str, Path]:
        """Each project's archive, as its settings name it (the default where they do not)."""
        paths: Dict[str, Path] = {}
        async with self.client() as c:
            for project_id in self.projects:
                path = self.default_archive(project_id)
                response = await c.get(f"{self.prefix(project_id)}/history/settings")
                if response.status_code == 200:
                    named = ((response.json() or {}).get("archive") or {}).get("path")
                    if named:
                        path = Path(named)
                if not inside(path, self.scratch):
                    raise SystemExit(
                        f"the Hub names an archive outside the scratch directory: {path}; stopping"
                    )
                paths[project_id] = path
        return paths

    async def set_windows(self, criterion: str, windows: Dict[str, Tuple[int, str]]) -> None:
        """Set *windows* on every project through the contract's route, confirming removal."""
        refused: List[str] = []
        async with self.client() as c:
            for project_id in self.projects:
                for kind, (days, action) in windows.items():
                    response = await c.put(
                        f"{self.prefix(project_id)}/history/settings/{kind}",
                        json={"window_days": days, "action": action, "confirm_removal": True},
                    )
                    body: Any = None
                    with contextlib.suppress(ValueError):
                        body = response.json()
                    echoed = (
                        isinstance(body, dict)
                        and body.get("window_days") == days
                        and body.get("action") == action
                    )
                    if response.status_code != 200 or not echoed:
                        refused.append(f"{project_id}/{kind} -> {response.status_code}")
        wanted = ", ".join(f"{k} {d}d {a}" for k, (d, a) in windows.items())
        check(
            criterion,
            "windows set through PUT /history/settings",
            not refused,
            f"{wanted} on {len(self.projects)} project(s)"
            + (f"; refused {len(refused)}: {', '.join(refused[:3])}" if refused else ""),
        )

    async def time_settings(self) -> None:
        criterion = "settings-content-and-speed"
        timings: List[float] = []
        status = 0
        kinds_ok = False
        async with self.client() as c:
            for _ in range(3):
                started = time.perf_counter()
                response = await c.get(f"{self.prefix(PROJECT)}/history/settings")
                timings.append((time.perf_counter() - started) * 1000)
                status = response.status_code
                if status == 200:
                    kinds = {k.get("kind"): k for k in (response.json() or {}).get("kinds", [])}
                    wanted = {"rows", "approx_mb", "oldest_at", "window_days", "action"}
                    kinds_ok = set(kinds) == set(TABLES) and all(
                        wanted <= set(k) for k in kinds.values()
                    )
                    for kind, row in sorted(kinds.items()):
                        info(
                            f"settings {kind}: rows={row.get('rows')} mb={row.get('approx_mb')} "
                            f"oldest={row.get('oldest_at')} window={row.get('window_days')} "
                            f"action={row.get('action')} archive={row.get('archive_state')} "
                            f"{row.get('archive_stopped_reason') or ''}"
                        )
        check(
            criterion,
            "GET /history/settings within 1 s, four kinds",
            status == 200 and kinds_ok and max(timings) <= SETTINGS_LIMIT_MS,
            f"status {status}, slowest {max(timings):.0f} ms of 3 (limit {SETTINGS_LIMIT_MS:g}), "
            f"four kinds with figures: {kinds_ok}",
        )

    # -- snapshot ----------------------------------------------------------------------------

    def _snapshot(self) -> Dict[str, int]:
        from hub.check_history import FLAKE_RATES_SQL

        self.snapshot.unlink(missing_ok=True)
        connection = open_copy(self.db)
        counts: Dict[str, int] = {}
        try:
            connection.execute(f"attach database '{self.snapshot.as_posix()}' as snap")
            for _kind, (table, key, age) in TABLES.items():
                names = columns_of(connection, table)
                extra = "kind" if table == "agent_outputs" else "null"
                connection.execute(
                    f"create table snap.{table} (key primary key, project_id, age, extra, hash)"
                )
                connection.execute(
                    f'insert into snap.{table} select "{key}", project_id, "{age}", {extra}, '
                    f"rowhash({quoted(names)}) from main.{table}"
                )
                counts[table] = connection.execute(f"select count(*) from snap.{table}").fetchone()[
                    0
                ]
                connection.commit()
            # The column order each hash was taken in, so the archive's rows hash the same way.
            connection.execute("create table snap.hashed_columns (tbl primary key, names)")
            connection.executemany(
                "insert into snap.hashed_columns values (?, ?)",
                [(t, json.dumps(columns_of(connection, t))) for t, _, _ in TABLES.values()],
            )
            connection.execute(
                "create table snap.flake (project_id, check_name, test_id, runs, window_runs, "
                "window_flips, flake_rate, primary key (project_id, check_name, test_id))"
            )
            for project_id in self.projects:
                sql = FLAKE_RATES_SQL.format(
                    source="(select * from main.test_history where project_id = ?)"
                )
                rows = connection.execute(sql, (project_id,)).fetchall()
                connection.executemany(
                    "insert into snap.flake values (?, ?, ?, ?, ?, ?, ?)",
                    [(project_id, r[0], r[1], r[2], r[4], r[5], r[6]) for r in rows],
                )
            connection.commit()
            counts["flake rows"] = connection.execute("select count(*) from snap.flake").fetchone()[
                0
            ]
        finally:
            connection.close()
        return counts

    async def recall_all(self) -> Dict[str, Any]:
        """Every checkpoint citation, recalled as the checkpoint's own agent: id -> what came back."""
        from hub.checkpoint_access import recall_observation

        connection = sqlite3.connect(str(self.db))
        try:
            rows = connection.execute(
                "select project_id, agent, citations from checkpoints where citations is not null"
            ).fetchall()
        finally:
            connection.close()
        results: Dict[str, Any] = {}
        async with self.sessions() as db:
            for project_id, agent, citations in rows:
                for entry in json.loads(citations) or []:
                    output_id = entry.get("id") if isinstance(entry, dict) else None
                    if not output_id:
                        continue
                    key = f"{project_id}|{agent}|{output_id}"
                    try:
                        results[key] = await recall_observation(db, agent, project_id, output_id)
                    except Exception as exc:  # noqa: BLE001 -- a refusal is an answer too
                        results[key] = f"refused: {type(exc).__name__}"
        return results

    # -- passes ------------------------------------------------------------------------------

    def live_counts(self) -> Dict[str, int]:
        connection = sqlite3.connect(str(self.db), timeout=60)
        try:
            return {
                table: connection.execute(f"select count(*) from {table}").fetchone()[0]
                for table, _, _ in TABLES.values()
            }
        finally:
            connection.close()

    @staticmethod
    def archive_has_rows(paths: Dict[str, Path]) -> bool:
        for path in paths.values():
            if not path.exists():
                continue
            try:
                connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=1)
                try:
                    for table, _, _ in TABLES.values():
                        try:
                            if connection.execute(f"select 1 from {table} limit 1").fetchone():
                                return True
                        except sqlite3.OperationalError:
                            continue
                finally:
                    connection.close()
            except sqlite3.Error:
                continue
        return False

    async def killed_pass(self, criterion: str, paths: Dict[str, Path], timeout: float) -> None:
        """One pass in a second Hub process on the copy, killed once the archive holds rows."""
        child_code = (
            "import asyncio, sys\n"
            "from hub import history_retention\n"
            "print('PASS STARTED', flush=True)\n"
            "asyncio.run(history_retention.sweep())\n"
            "print('PASS FINISHED', flush=True)\n"
        )
        env = dict(os.environ)
        process = subprocess.Popen(
            [sys.executable, "-c", child_code],
            cwd=str(REPO / "hub"),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        started = time.perf_counter()
        killed_running = False
        saw_rows = False
        while time.perf_counter() - started < timeout:
            if process.poll() is not None:
                break
            if await asyncio.to_thread(self.archive_has_rows, paths):
                saw_rows = True
                break
            await asyncio.sleep(0.1)
        if process.poll() is None:
            process.kill()  # TerminateProcess on Windows: no cleanup, no commit, mid-pass
            killed_running = True
        output = (process.communicate(timeout=60)[0] or "").strip()
        elapsed = time.perf_counter() - started
        tail = " | ".join(output.splitlines()[-2:])[-240:]
        check(
            criterion,
            "a pass is killed mid-pass, after archiving",
            killed_running and saw_rows,
            f"killed while running: {killed_running}, archive held rows: {saw_rows}, "
            f"after {elapsed:.1f}s" + (f"; child said: {tail}" if tail else ""),
        )
        # A restarted Hub holds no connection the killed one shared.
        await self.engine.dispose()

    async def passes_until_idle(self, limit: int = 200) -> Tuple[int, Optional[datetime], int]:
        """Run `history_retention.sweep` until a pass changes no live count or removes nothing.
        Returns the passes run, when the last one started, and the rows the passes removed."""
        if self.retention is None or not hasattr(self.retention, "sweep"):
            return 0, None, 0
        before = await asyncio.to_thread(self.live_counts)
        passes = 0
        removed = 0
        last_start: Optional[datetime] = None
        while passes < limit:
            last_start = datetime.now(timezone.utc)
            started = time.perf_counter()
            report = await self.retention.sweep()
            passes += 1
            kinds = [k for per_project in report.values() for k in per_project.values()]
            removed += sum(k.get("removed", 0) for k in kinds)
            info(
                f"pass {passes}: removed {sum(k.get('removed', 0) for k in kinds)} row(s) in "
                f"{sum(k.get('batches', 0) for k in kinds)} batch(es), "
                f"{time.perf_counter() - started:.1f}s; longest write-lock hold "
                f"{max([k.get('longest_hold_ms', 0) for k in kinds] or [0])} ms, longest "
                f"checkpoint {max([k.get('longest_checkpoint_ms', 0) for k in kinds] or [0])} ms"
            )
            after = await asyncio.to_thread(self.live_counts)
            # Under the backlog drive's writes the live counts never stand still, so a pass that
            # removed nothing is the other way to be idle.
            if after == before or not any(k.get("removed") for k in kinds):
                break
            before = after
        return passes, last_start, removed

    # -- the after-state ---------------------------------------------------------------------

    def _compare(
        self,
        criterion: str,
        windows: Dict[str, Tuple[int, str]],
        final_start: datetime,
        paths: Dict[str, Path],
    ) -> None:
        from hub.check_history import FLAKE_RATES_SQL

        connection = open_copy(self.db)
        try:
            connection.execute(f"attach database '{self.snapshot.as_posix()}' as snap")
            hashed = {
                t: json.loads(n)
                for t, n in connection.execute("select tbl, names from snap.hashed_columns")
            }
            # 1. Removed rows: archived exactly once with the snapshot's content, or deleted.
            removed_total = 0
            missing = duplicated = changed = inside_window = deleted_but_archived = 0
            schema_problems: List[str] = []
            for kind, (table, key, _age) in TABLES.items():
                days, action = windows.get(kind, (None, None))
                removed = connection.execute(
                    f"select s.key, s.project_id, s.age, s.hash from snap.{table} s "
                    f'where not exists (select 1 from main.{table} l where l."{key}" = s.key)'
                ).fetchall()
                removed_total += len(removed)
                info(f"{table}: {len(removed)} row(s) left the live database")
                if not removed:
                    continue
                first_cutoff = stamp(final_start - timedelta(days=days)) if days else None
                for _k, _p, row_age, _h in removed:
                    # A removed row must have been outside the window when the passes ran.
                    if first_cutoff is None or row_age >= first_cutoff:
                        inside_window += 1
                by_project: Dict[str, List[Tuple[Any, bytes]]] = {}
                for row_key, project_id, _a, row_hash in removed:
                    by_project.setdefault(project_id, []).append((row_key, row_hash))
                for project_id, rows in by_project.items():
                    path = paths.get(project_id) or self.default_archive(project_id)
                    present = path.exists()
                    if present:
                        connection.execute(f"attach database '{path.as_posix()}' as arc")
                    try:
                        archived_cols = columns_of(connection, table, "arc") if present else []
                        if action != "archive":
                            if archived_cols:
                                keys = [r[0] for r in rows]
                                for i in range(0, len(keys), 500):
                                    chunk = keys[i : i + 500]
                                    deleted_but_archived += connection.execute(
                                        f'select count(*) from arc.{table} where "{key}" in '
                                        f"({','.join('?' * len(chunk))})",
                                        chunk,
                                    ).fetchone()[0]
                            continue
                        lacking = [c for c in hashed[table] if c not in archived_cols]
                        if lacking:
                            schema_problems.append(f"{project_id}:{table} lacks {lacking[:3]}")
                            missing += len(rows)
                            continue
                        connection.execute("drop table if exists temp.gone")
                        connection.execute("create temp table gone (key primary key, hash)")
                        connection.executemany("insert into temp.gone values (?, ?)", rows)
                        missing += connection.execute(
                            f"select count(*) from temp.gone g where not exists "
                            f'(select 1 from arc.{table} a where a."{key}" = g.key)'
                        ).fetchone()[0]
                        duplicated += connection.execute(
                            f'select count(*) from (select a."{key}" from arc.{table} a '
                            f'join temp.gone g on g.key = a."{key}" group by a."{key}" '
                            "having count(*) > 1)"
                        ).fetchone()[0]
                        changed += connection.execute(
                            f"select count(*) from temp.gone g join arc.{table} a "
                            f'on a."{key}" = g.key '
                            f"where rowhash({quoted(hashed[table], 'a')}) != g.hash"
                        ).fetchone()[0]
                    finally:
                        if present:
                            # The temp-table insert opened a transaction, and SQLite refuses to
                            # detach inside one ("database arc is locked").
                            connection.commit()
                            connection.execute("detach database arc")
            archived_kinds = [k for k, (_d, a) in windows.items() if a == "archive"]
            check(
                criterion,
                "the passes removed rows",
                removed_total > 0,
                f"{removed_total} row(s) removed in all",
            )
            check(
                criterion,
                "every archived row is in the archive once",
                removed_total > 0 and missing == 0 and duplicated == 0 and not schema_problems,
                f"kinds {', '.join(archived_kinds)}: {missing} missing from the archive, "
                f"{duplicated} archived more than once"
                + (f"; {'; '.join(schema_problems[:3])}" if schema_problems else ""),
            )
            check(
                criterion,
                "every archived row has its snapshot's content",
                removed_total > 0 and changed == 0 and missing == 0,
                f"{changed} archived row(s) whose content hash differs from the before-snapshot",
            )
            check(
                criterion,
                "delete-action rows are not archived",
                deleted_but_archived == 0,
                f"{deleted_but_archived} event-log row(s) deleted under delete found in an archive",
            )
            check(
                criterion,
                "no removed row was inside its window",
                inside_window == 0,
                f"{inside_window} removed row(s) younger than their window",
            )

            # 2. No live row older than its window, except text lines and the test floor.
            too_old: Dict[str, int] = {}
            for kind, (days, _action) in windows.items():
                table, _key, age = TABLES[kind]
                cutoff = stamp(final_start - timedelta(days=days))
                if table == "agent_outputs":
                    sql = (
                        f'select count(*) from agent_outputs where "{age}" < ? '
                        "and coalesce(kind, '') != 'text'"
                    )
                    too_old[table] = connection.execute(sql, (cutoff,)).fetchone()[0]
                elif table == "test_history":
                    sql = f"""
                    with running as (
                      select distinct project_id, check_name, test_id from test_history
                      where recorded_at >= :cut
                    ), old as (
                      select h.id, h.project_id, h.check_name, h.test_id from test_history h
                      where h.recorded_at < :cut
                    ), ranked as (
                      select id, row_number() over (
                        partition by project_id, check_name, test_id order by id desc) as rn
                      from test_history
                      where (project_id, check_name, test_id) in (select * from running)
                    )
                    select count(*) from old o
                    where o.id not in (select id from ranked where rn <= {FLOOR})
                    """
                    too_old[table] = connection.execute(sql, {"cut": cutoff}).fetchone()[0]
                else:
                    sql = f'select count(*) from {table} where "{age}" < ?'
                    too_old[table] = connection.execute(sql, (cutoff,)).fetchone()[0]
            check(
                criterion,
                "no live row is older than its window",
                not any(too_old.values()),
                ", ".join(f"{t} {n}" for t, n in too_old.items())
                + " row(s) past the window (text lines and floored results exempt)",
            )
            text_lost = connection.execute(
                "select count(*) from snap.agent_outputs s where s.extra = 'text' and not exists "
                "(select 1 from main.agent_outputs l where l.id = s.key)"
            ).fetchone()[0]
            check(
                criterion,
                "every agent text line is still live",
                text_lost == 0,
                f"{text_lost} text line(s) removed",
            )

            # 3. Every still-running test's flake figures equal the snapshot's.
            days = windows.get("test_results", (None, None))[0]
            if days is not None:
                cutoff = stamp(final_start - timedelta(days=days))
                differs = compared = 0
                examples: List[str] = []
                for project_id in self.projects:
                    sql = FLAKE_RATES_SQL.format(
                        source="(select * from main.test_history where project_id = ?)"
                    )
                    after = {
                        (r[0], r[1]): (r[4], r[5], r[6])
                        for r in connection.execute(sql, (project_id,)).fetchall()
                    }
                    running = connection.execute(
                        "select distinct check_name, test_id from test_history "
                        "where project_id = ? and recorded_at >= ?",
                        (project_id, cutoff),
                    ).fetchall()
                    for check_name, test_id in running:
                        before = connection.execute(
                            "select window_runs, window_flips, flake_rate from snap.flake "
                            "where project_id = ? and check_name = ? and test_id = ?",
                            (project_id, check_name, test_id),
                        ).fetchone()
                        if before is None:
                            continue  # first recorded after the snapshot
                        compared += 1
                        if tuple(before) != after.get((check_name, test_id)):
                            differs += 1
                            if len(examples) < 2:
                                examples.append(
                                    f"{check_name}:{test_id[-40:]} {tuple(before)} -> "
                                    f"{after.get((check_name, test_id))}"
                                )
                check(
                    criterion,
                    "every still-running test's flake rate unchanged",
                    compared > 0 and differs == 0,
                    f"{differs} of {compared} still-running test(s) differ"
                    + (f": {'; '.join(examples)}" if examples else ""),
                )
        finally:
            connection.close()

    # -- criteria ----------------------------------------------------------------------------

    async def retention_on_copy(self, kill_timeout: float) -> None:
        criterion = "drive-retention-on-operator-copy"
        print(f"\n== {criterion}", flush=True)
        await self.set_windows(criterion, MAIN_WINDOWS)
        paths = await self.archive_paths()
        started = time.perf_counter()
        counts = await asyncio.to_thread(self._snapshot)
        info(f"snapshot in {time.perf_counter() - started:.0f}s: {counts}")
        started = time.perf_counter()
        recalled_before = await self.recall_all()
        resolved = sum(1 for v in recalled_before.values() if isinstance(v, dict))
        info(
            f"{len(recalled_before)} checkpoint citation(s) recalled, {resolved} resolve, "
            f"in {time.perf_counter() - started:.0f}s"
        )
        check(
            criterion,
            "history_retention.sweep exists",
            self.retention is not None and hasattr(self.retention, "sweep"),
            self.retention_error or "hub.history_retention imported",
        )
        await self.killed_pass(criterion, paths, kill_timeout)
        async with Probe() as probe:
            started = time.perf_counter()
            passes, last_start, removed = await self.passes_until_idle()
            elapsed = time.perf_counter() - started
        info(f"{passes} pass(es) after the restart removed {removed} row(s) in {elapsed:.0f}s")
        final_start = last_start or datetime.now(timezone.utc)
        await asyncio.to_thread(self._compare, criterion, MAIN_WINDOWS, final_start, paths)
        recalled_after = await self.recall_all()
        broken = [
            k
            for k, v in recalled_before.items()
            if isinstance(v, dict) and recalled_after.get(k) != v
        ]
        check(
            criterion,
            "every checkpoint citation resolves through recall",
            not broken,
            f"{len(broken)} of {resolved} resolving citation(s) changed or stopped resolving",
        )
        check(
            criterion,
            "loop-lag probe: no stall over 100 ms",
            probe.worst * 1000 <= STALL_LIMIT_MS,
            f"worst stall {probe.worst * 1000:.1f} ms over {probe.samples} samples, "
            f"{passes} pass(es)",
        )

    async def backlog_no_stall(self, minimum_seconds: float) -> None:
        criterion = "backlog-no-stall"
        print(f"\n== {criterion}", flush=True)
        from hub import check_history
        from hub.output_recording import record_agent_output

        cutoff = stamp(datetime.now(timezone.utc) - timedelta(days=1))
        connection = sqlite3.connect(str(self.db))
        try:
            backlog = connection.execute(
                "select count(*) from test_history where recorded_at < ?", (cutoff,)
            ).fetchone()[0]
        finally:
            connection.close()
        info(f"{backlog} test result(s) older than 1 day before the pass")
        # The Hub's own maintenance (`stalls.py`) archives finished conversations, so the
        # operator's Hub reads none of them in a poll; a copy taken before that existed holds
        # thousands, and without this its burst measures them, not the pass (HSB-7, HSB-9).
        from hub.conversation_archive import archive_finished_conversations

        async with self.sessions() as db:
            archived = await archive_finished_conversations(db)
        info(f"{archived} finished conversation(s) archived first, as the Hub's maintenance does")
        await self.set_windows(criterion, BACKLOG_WINDOWS)
        # Archiving thousands of conversations above leaves a WAL the Hub's checkpointer would
        # have copied long before a pass ran; copied under the load, its sync is the setup's cost,
        # not the pass's. Copy it now and let the disk settle.
        await self._checkpoint_wal()
        await asyncio.sleep(5)

        locked_warnings: List[str] = []

        class _Catch(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                locked_warnings.append(record.getMessage())

        catcher = _Catch(level=logging.WARNING)
        logging.getLogger("hub.check_history").addHandler(catcher)

        writes: List[float] = []
        #: Each write's end (perf_counter), path and ms, for the timeline beside the pass's batches.
        written: List[Tuple[float, str, float]] = []
        batches: List[Dict[str, Any]] = []
        failures: List[str] = []
        bursts: List[float] = []
        by_url: Dict[str, float] = {}
        stop = asyncio.Event()
        urls = [
            f"{self.prefix(PROJECT)}/{tail}"
            for tail in (
                "agents",
                "loops",
                "conversations",
                f"agents/{self.agent}/output",
                "accounting",
                f"agent/{self.agent}/conversations",
                "tasks",
                "questions",
            )
        ]

        async def writer() -> None:
            n = 0
            while not stop.is_set():
                tick = time.perf_counter()
                n += 1
                try:
                    started = time.perf_counter()
                    async with self.sessions() as db:
                        await record_agent_output(
                            db,
                            PROJECT,
                            self.agent,
                            content=f"history drive line {n}",
                            session_id=None,
                            conversation_id=self.conversation,
                            kind="tool_result",
                        )
                    writes.append((time.perf_counter() - started) * 1000)
                    written.append((time.perf_counter(), "output", writes[-1]))
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"output: {type(exc).__name__}: {str(exc)[:80]}")
                before = len(locked_warnings)
                started = time.perf_counter()
                await check_history.record(
                    project_id=PROJECT,
                    check_run_id=f"hsbdrive-{n}",
                    phase="drive",
                    commit_sha=None,
                    check_name="history-drive",
                    taken=({f"tests/drive.py::test_{i}": "passed" for i in range(50)}, {}),
                    result={},
                )
                writes.append((time.perf_counter() - started) * 1000)
                written.append((time.perf_counter(), "checks", writes[-1]))
                if len(locked_warnings) > before:
                    failures.append(f"check results: {locked_warnings[-1][:80]}")
                await asyncio.sleep(max(0.0, 1.0 - (time.perf_counter() - tick)))

        async def burster() -> None:
            async with self.client() as c:
                while not stop.is_set():
                    tick = time.perf_counter()

                    async def one(url: str) -> float:
                        started = time.perf_counter()
                        response = await c.get(url)
                        if response.status_code != 200:
                            failures.append(
                                f"burst {url.rsplit('/', 1)[-1]} {response.status_code}"
                            )
                        took = (time.perf_counter() - started) * 1000
                        name = url.split(PROJECT, 1)[-1]
                        by_url[name] = max(by_url.get(name, 0.0), took)
                        return took

                    took = await asyncio.gather(*[one(urls[i % len(urls)]) for i in range(24)])
                    bursts.append(max(took))
                    await asyncio.sleep(max(0.0, 10.0 - (time.perf_counter() - tick)))

        retention = self.retention
        if retention is not None and hasattr(retention, "_on_batch"):
            retention._on_batch = batches.append
        with LockWaits(self.db) as lock_waits:
            async with Probe() as probe:
                load = [asyncio.create_task(writer()), asyncio.create_task(burster())]
                started = time.perf_counter()
                passes, _last, removed = await self.passes_until_idle()
                while time.perf_counter() - started < minimum_seconds:
                    await asyncio.sleep(0.5)
                elapsed = time.perf_counter() - started
                stop.set()
                await asyncio.gather(*load)
        if retention is not None and hasattr(retention, "_on_batch"):
            retention._on_batch = None
        logging.getLogger("hub.check_history").removeHandler(catcher)
        self.timeline(started, batches, written, lock_waits.waits)
        info(f"{passes} pass(es) removed {removed} row(s) in {elapsed:.0f}s under load")
        info(
            "slowest request of each burst, in order (ms): " + ", ".join(f"{b:.0f}" for b in bursts)
        )
        info(
            "slowest answer per request of the mix (ms): "
            + ", ".join(f"{u} {t:.0f}" for u, t in sorted(by_url.items(), key=lambda x: -x[1]))
        )
        info(
            "writes over 100 ms, in order (n: ms): "
            + ", ".join(f"{i}: {w:.0f}" for i, w in enumerate(writes) if w > 100)
        )
        # The criterion asks that the first pass *meet* more than a million rows. It cannot remove
        # that many on the operator's copy: each still-running test keeps its newest 100 (FR-4),
        # about 1.28 M of the 1.6 M old results there. `removed` is also net of the writer's rows.
        check(
            criterion,
            "the first pass met >1 M rows and removed some",
            backlog > 1_000_000 and removed > 0,
            f"{backlog} old result(s) before, {removed} row(s) removed (net of the load's writes)",
        )
        check(
            criterion,
            "loop-lag probe: no stall over 100 ms",
            probe.worst * 1000 <= STALL_LIMIT_MS,
            f"worst stall {probe.worst * 1000:.1f} ms over {probe.samples} samples",
        )
        check(
            criterion,
            "every 24-request burst within 600 ms",
            bool(bursts) and max(bursts) <= BURST_LIMIT_MS,
            f"{len(bursts)} burst(s), slowest request {max(bursts or [0]):.0f} ms",
        )
        info(
            f"whole writes (lock wait plus the write's own commit): {len(writes)}, median "
            f"{statistics.median(writes or [0]):.0f} ms, slowest {max(writes or [0]):.0f} ms, "
            f"{sum(1 for w in writes if w > WRITE_WAIT_LIMIT_MS)} over {WRITE_WAIT_LIMIT_MS:.0f} ms"
        )
        waits = [w * 1000 for _at, w in lock_waits.waits]
        check(
            criterion,
            "every write waits <= 250 ms",
            bool(waits) and max(waits) <= WRITE_WAIT_LIMIT_MS,
            f"{len(waits)} write-lock wait(s) probed every {LOCK_PROBE_SECONDS * 1000:.0f} ms: "
            f"median {statistics.median(waits or [0]):.1f} ms, slowest {max(waits or [0]):.0f} ms",
        )
        check(
            criterion,
            "no write fails as locked",
            not failures,
            f"{len(failures)} failure(s)" + (f": {'; '.join(failures[:3])}" if failures else ""),
        )

    @staticmethod
    def timeline(
        started: float,
        batches: List[Dict[str, Any]],
        written: List[Tuple[float, str, float]],
        waits: List[Tuple[float, float]],
    ) -> None:
        """The pass's batches beside the writes and lock waits, on one clock, for finding what a
        slow write lined up with: the costliest batches, and every slow write or wait."""
        if batches:
            for name in ("hold", "archive", "checkpoint"):
                values = sorted(b[name] * 1000 for b in batches)
                info(
                    f"batch {name}: median {statistics.median(values):.1f} ms, p99 "
                    f"{values[int(len(values) * 0.99)]:.1f} ms, max {values[-1]:.1f} ms over "
                    f"{len(values)} batch(es); rows per batch median "
                    f"{statistics.median(b['rows'] for b in batches):.0f}"
                )
        info(
            "write-lock waits over 100 ms: "
            f"{sum(1 for _at, w in waits if w > 0.1)}, over 250 ms: "
            f"{sum(1 for _at, w in waits if w > 0.25)}; batches holding over 150 ms: "
            f"{sum(1 for b in batches if b['hold'] > 0.15)}, checkpoints over 500 ms: "
            f"{sum(1 for b in batches if b['checkpoint'] > 0.5)}"
        )
        events: List[Tuple[float, str]] = []
        for b in batches:
            if b["hold"] > 0.15 or b["checkpoint"] > 0.5:
                events.append(
                    (
                        b["at"],
                        f"batch {b['kind']} {b['rows']} rows: hold {b['hold'] * 1000:.0f} "
                        f"(archive {b['archive'] * 1000:.0f}) checkpoint "
                        f"{b['checkpoint'] * 1000:.0f}",
                    )
                )

        def nearest(at: float) -> str:
            """The batch that ended last before *at*, and how long before."""
            before = [b for b in batches if b["at"] <= at]
            if not before:
                return "no batch before it"
            b = before[-1]
            return (
                f"last batch ended {at - b['at']:.2f}s before: {b['rows']} rows, hold "
                f"{b['hold'] * 1000:.0f}, checkpoint {b['checkpoint'] * 1000:.0f}"
            )

        events += [
            (at, f"write {path} {ms:.0f} ({nearest(at - ms / 1000)})")
            for at, path, ms in written
            if ms > 250
        ]
        events += [
            (at, f"lock wait {w * 1000:.0f} ({nearest(at - w)})") for at, w in waits if w > 0.25
        ]
        for at, what in sorted(events)[:80]:
            info(f"  t={at - started:7.1f}s {what}")
        if len(events) > 80:
            info(f"  ... {len(events) - 80} more")

    async def _checkpoint_wal(self) -> Tuple[int, int, int]:
        async with self.engine.connect() as conn:
            await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
            page = (await conn.exec_driver_sql("PRAGMA page_size")).scalar()
            free = (await conn.exec_driver_sql("PRAGMA freelist_count")).scalar()
        return self.db.stat().st_size, int(free or 0), int(page or 4096)

    async def freed_space_reused(self, after_main: bool) -> None:
        criterion = "freed-space-reused-on-copy"
        print(f"\n== {criterion}", flush=True)
        from hub import check_history
        from hub.output_recording import record_agent_output

        if not after_main:
            await self.set_windows(criterion, MAIN_WINDOWS)
            passes, _last, removed = await self.passes_until_idle()
            info(f"{passes} pass(es) removed {removed} row(s) before measuring")
        size0, free0, page = await self._checkpoint_wal()
        freed = free0 * page
        info(f"file {size0 / 2**20:.1f} MB, freelist {free0} page(s) = {freed / 2**20:.1f} MB")
        check(criterion, "the pass freed space", free0 > 100, f"{free0} free page(s)")
        target = int(freed * 0.9)
        written = output_bytes = result_bytes = 0
        n = 0
        line = 60_000
        while written < target:
            n += 1
            if n % 10:
                content = (f"history drive reuse line {n} " * 3000)[: min(line, target - written)]
                async with self.sessions() as db:
                    await record_agent_output(
                        db,
                        PROJECT,
                        self.agent,
                        content=content,
                        session_id=None,
                        conversation_id=self.conversation,
                        kind="tool_result",
                    )
                output_bytes += len(content.encode())
            else:
                tests = {
                    f"tests/reuse_drive.py::test_case_number_{n}_{i}": "passed" for i in range(200)
                }
                await check_history.record(
                    project_id=PROJECT,
                    check_name="history-drive-reuse",
                    check_run_id=f"hsbreuse-{n}",
                    phase="drive",
                    commit_sha=None,
                    taken=(tests, {}),
                    result={},
                )
                # Summed column lengths of the rows written, as the design measures table bytes.
                result_bytes += sum(len(t) + 19 + 6 + 26 + 13 + 17 + 5 for t in tests)
            written = output_bytes + result_bytes
        size1, free1, _ = await self._checkpoint_wal()
        info(
            f"wrote {written / 2**20:.1f} MB ({output_bytes / 2**20:.1f} MB output lines, "
            f"{result_bytes / 2**20:.1f} MB check results) = "
            f"{(written / freed * 100) if freed else 0:.0f}% of the freed bytes"
        )
        check(
            criterion,
            "the database file did not grow",
            free0 > 100 and size1 == size0,
            f"{size0} -> {size1} bytes",
        )
        check(
            criterion,
            "the freelist shrank",
            free0 > 100 and free1 < free0,
            f"{free0} -> {free1} free page(s)",
        )


def summarise(criteria: List[str], crashed: Dict[str, str]) -> int:
    failed = [r for r in RESULTS if not r["ok"]]
    print()
    print(f"{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    for criterion in criteria:
        mine = [r for r in RESULTS if r["criterion"] == criterion]
        bad = [r for r in mine if not r["ok"]]
        reached = criterion not in crashed and bool(mine)
        detail = (
            f"crashed: {crashed[criterion]}"
            if criterion in crashed
            else f"{len(mine) - len(bad)} passed, {len(bad)} failed"
            + (f" (first: {bad[0]['check']})" if bad else "")
        )
        print(
            f"check {criterion}: reached={'yes' if reached else 'no'} "
            f"failed_at_assertion={'yes' if bad and reached else 'no'} -- {detail}"
        )
    return 1 if failed or crashed else 0


async def main(args: argparse.Namespace, db: Path, scratch: Path) -> int:
    drive = Drive(db, scratch)
    info(f"{len(drive.projects)} project(s); load agent {drive.agent}")
    # The app's lifespan is never entered here, so do the one thing of its start-up the loop's
    # stalls depend on: the heap start-up built is frozen out of every full collection (F1115).
    from hub.main import freeze_startup_heap

    freeze_startup_heap()
    run_main = not args.backlog
    plan: List[Tuple[str, Any]] = []
    if args.backlog:
        plan.append(("backlog-no-stall", lambda: drive.backlog_no_stall(args.min_load_seconds)))
    elif run_main and not (args.reuse and args.reuse_only):
        plan.append(
            ("drive-retention-on-operator-copy", lambda: drive.retention_on_copy(args.kill_timeout))
        )
    if args.reuse:
        after_main = bool(plan) and plan[0][0] == "drive-retention-on-operator-copy"
        plan.append(("freed-space-reused-on-copy", lambda: drive.freed_space_reused(after_main)))
    plan.append(("settings-content-and-speed", drive.time_settings))
    crashed: Dict[str, str] = {}
    for criterion, work in plan:
        try:
            await work()
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001 -- reported as not reached, then the next runs
            traceback.print_exc()
            crashed[criterion] = f"{type(exc).__name__}: {str(exc)[:160]}"
    await asyncio.sleep(0.2)
    await drive.engine.dispose()
    return summarise([c for c, _ in plan], crashed)


def entry() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, required=True, help="a backup-API copy")
    parser.add_argument(
        "--scratch", type=Path, default=Path(tempfile.gettempdir()) / "aw-history-retention"
    )
    parser.add_argument("--backlog", action="store_true", help="run backlog-no-stall instead")
    parser.add_argument("--reuse", action="store_true", help="also run freed-space-reused-on-copy")
    parser.add_argument(
        "--reuse-only", action="store_true", help="with --reuse: skip the retention invariants"
    )
    parser.add_argument("--kill-timeout", type=float, default=300.0)
    parser.add_argument("--min-load-seconds", type=float, default=30.0)
    parser.add_argument(
        "--check-guard", action="store_true", help="show the source guard refusing --source"
    )
    args = parser.parse_args()

    scratch = args.scratch.resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    db_copy = scratch / "history.db"
    if args.check_guard:
        try:
            copy_database(args.source, scratch / "guard-check.db", scratch)
        except SystemExit as refused:
            print(f"refused: {refused}")
            return 0
        print(f"NOT refused: {args.source} was copied")
        return 1

    archives = scratch / "archives"
    if archives.exists():
        for old in archives.glob("*.history.db*"):
            old.unlink()
    started = time.perf_counter()
    copy_database(args.source, db_copy, scratch)
    info(
        f"backup-API copy {db_copy} ({db_copy.stat().st_size / 2**20:.0f} MB) in "
        f"{time.perf_counter() - started:.0f}s"
    )
    had, now, took = migrate_to_head(db_copy)
    connection = sqlite3.connect(str(db_copy))
    try:
        indexed = bool(
            connection.execute(
                "select 1 from sqlite_master where type = 'index' and name = ?", (INDEX,)
            ).fetchone()
        )
    finally:
        connection.close()
    info(
        f"migration {had} -> {now} took {took:.1f}s; {INDEX} "
        + ("built in it" if indexed else "not present (no migration builds it yet)")
    )
    disable_background_work(db_copy)

    home = scratch / "home"
    home.mkdir(exist_ok=True)
    for name in ("HOME", "USERPROFILE"):
        os.environ[name] = str(home)
    for name in list(os.environ):
        if name.startswith("AW_RUN") or name in ("AW_BOOTSTRAP_API_KEY", "AW_HUB_URL"):
            os.environ.pop(name)
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_copy.as_posix()}"
    # The address a run would be told to call back on; port 9 is never 8000/8010, and no run starts.
    os.environ["HUB_URL"] = "http://127.0.0.1:9"
    sys.path.insert(0, str(REPO / "hub"))
    logging.basicConfig(level=logging.ERROR)
    info(f"scratch Hub on {db_copy} (in process, no socket, lifespan off)")
    return asyncio.run(main(args, db_copy, scratch))


if __name__ == "__main__":
    sys.exit(entry())
