"""Acceptance drive for `dashboards-read-the-archive` (spec/changes/maroon-griffin, Tier 2: the
query authorizer gains a second source).

Runs every saved dashboard panel over two copies of the operator's database, one frozen (A) and
one whose old history the retention pass has moved to its archive (B), and prints one PASS/FAIL
line per invariant of the spec's criteria:

- `drive-panels-across-split` (FR-2, default run): B's policies are set to traces 3 days, test
  results 3 days and agent output 7 days, all archive, through `PUT /history/settings/{kind}`, and
  `history_retention.sweep` runs on B until a pass removes nothing. Every saved panel of every
  project is then run through `dashboard_query.run_query` on A, on B, and on A again, with a fixed
  set of literal-date panels spanning the split on A and B. A saved panel passes when B's rows
  equal one of its two A runs; a panel whose A runs differ is reported as drifting, with the diff.
  B's archive is then renamed away and the panels over archived tables are run on B again: they
  must return different rows and carry `archive_note`. The archive file's SHA-256 and a content
  hash of B's four live tables are taken before and after all of the queries.
- `panels-within-limit` (FR-8, default run): each saved panel that answered within the time limit
  on A answers within it on B, and that answer read live and archive: its rows equal one of A's
  runs and it carries no `archive_note` (a B answering fast because it never read the archive is
  not FR-8's behaviour). Every panel's time on A and on B is printed.
- `index-build-no-stall` and `indexes-match-live` (FR-7, `--index-build`): the first pass over the
  real archive (primary keys only) is run once, with a 10 ms loop-lag sampler beside it and a trace
  on every connection the pass opens to an archive. The build is the span from the first
  `CREATE INDEX` the pass sends an archive to the next statement after its last one. Shorter than
  200 ms is `FAIL: unobserved`; a stall over 100 ms inside it fails. The archive's size before and
  after is printed, and each live index of the four tables must have an archive index with the
  same columns or expressions, order and WHERE clause.

Queries run in child processes of this script (`--query-runner`), each a scratch Hub started from
source with `DATABASE_URL` naming copy A or copy B, so each copy's queries find that copy's own
archive however the Hub resolves it. The retention pass runs in this process, bound to B.

Safety, by construction (`history_retention_drive.py`'s pattern):

- The source database and its archives are copied with SQLite's backup API, opened read-only,
  into the scratch directory; the Hubs only ever open those copies. The operator's live database
  and its live archive folder are refused as sources (`--make-copy` is the one way to read them,
  read-only, into a folder that is not theirs).
- Every project in the copies is unbound from its directory and their jobs, loops, queued input
  and running runs are disabled.
- No socket is opened: requests go through `httpx.ASGITransport`, and the app's lifespan is never
  entered. Nothing contacts :8000 or :8010.
- When the source, or its project's archive, is missing, the drive prints a FAIL naming the cause
  and stops, counting nothing as passed.

    py -3.11 scripts/drive/dashboard_archive_drive.py --make-copy <dir>
    py -3.11 scripts/drive/dashboard_archive_drive.py --source <dir>/agentweave.db
    py -3.11 scripts/drive/dashboard_archive_drive.py --source <dir>/agentweave.db --index-build

`--archives` names the folder holding the source's `<project>.history.db` files (default: the
`archives` folder beside `--source`, where the Hub keeps them by default). Each invocation takes
its own fresh copies. Exit status 0 when every check passes, 1 otherwise. The last lines are one
`check <criterion>: reached=... failed_at_assertion=...` line per criterion run.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from history_retention_drive import (  # noqa: E402 -- the sibling drive's safety helpers
    LIVE_DB,
    OPERATOR_KEY,
    PROJECT,
    REPO,
    RESULTS,
    SAMPLE,
    STALL_LIMIT_MS,
    TABLES,
    check,
    copy_database,
    disable_background_work,
    info,
    inside,
    migrate_to_head,
    rowhash,
    summarise,
)

LIVE_ARCHIVES = (LIVE_DB.parent / "archives").resolve()
#: drive-panels-across-split's windows on B: (days, action). The event log is left alone.
B_WINDOWS: Dict[str, Tuple[int, str]] = {
    "traces": (3, "archive"),
    "test_results": (3, "archive"),
    "agent_output": (7, "archive"),
}
ARCHIVED_TABLES = tuple(TABLES[k][0] for k in B_WINDOWS)
FOUR_TABLES = tuple(t for t, _k, _a in TABLES.values())
LIMIT_SECONDS = 10.0  # aw_dashboard_query_timeout (config.py)
BUILD_MIN_SECONDS = 0.200
#: How far past the build's end a late sample still counts as the build's stall.
STALL_TAIL_SECONDS = 0.2


# ---------------------------------------------------------------------------------------------
# Copies
# ---------------------------------------------------------------------------------------------


def backup(source: Path, target: Path) -> None:
    """SQLite backup-API copy of *source*, opened read-only, to *target* (replaced)."""
    for suffix in ("", "-wal", "-shm"):
        Path(str(target) + suffix).unlink(missing_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{source.resolve().as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


def archive_files(folder: Path) -> List[Path]:
    return sorted(folder.glob("*.history.db")) if folder.is_dir() else []


def make_copy(target: Path) -> int:
    """Read the operator's live database and archives, read-only, into *target*."""
    target = target.resolve()
    if target == LIVE_DB.parent.resolve() or inside(target, LIVE_ARCHIVES):
        raise SystemExit(f"refusing to write a copy into the operator's data folder: {target}")
    started = time.perf_counter()
    backup(LIVE_DB, target / "agentweave.db")
    for path in archive_files(LIVE_ARCHIVES):
        backup(path, target / "archives" / path.name)
    info(
        f"copied {LIVE_DB} and {len(archive_files(LIVE_ARCHIVES))} archive(s) into {target} in "
        f"{time.perf_counter() - started:.0f}s"
    )
    print(f"--source {target / 'agentweave.db'}")
    return 0


def stop_with(criteria: Sequence[str], cause: str) -> int:
    """The drive cannot run: one FAIL naming the cause, every criterion not reached."""
    check(criteria[0], "the drive can run", False, cause)
    return summarise(list(criteria), dict.fromkeys(criteria, cause))


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    for part in (path, Path(f"{path}-wal")):
        if part.exists():
            with open(part, "rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(block)
        digest.update(b"|")
    return digest.hexdigest()


def live_tables_hash(db: Path) -> str:
    """One content hash over every row of the four live tables, in primary-key order."""
    connection = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    connection.create_function("rowhash", -1, rowhash, deterministic=True)
    digest = hashlib.sha256()
    try:
        for table, key, _age in TABLES.values():
            names = [r[1] for r in connection.execute(f"pragma table_info({table})")]
            cols = ", ".join(f'"{n}"' for n in names)
            for (value,) in connection.execute(
                f'select rowhash({cols}) from {table} order by "{key}"'
            ):
                digest.update(value)
            digest.update(table.encode())
    finally:
        connection.close()
    return digest.hexdigest()


def file_size(path: Path) -> Tuple[int, int]:
    main = path.stat().st_size if path.exists() else 0
    wal = Path(f"{path}-wal")
    return main, wal.stat().st_size if wal.exists() else 0


def archive_counts(path: Path) -> Dict[str, int]:
    if not path.exists():
        return {}
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        present = {r[0] for r in connection.execute("select name from sqlite_master")}
        return {
            t: connection.execute(f"select count(*) from {t}").fetchone()[0]
            for t in FOUR_TABLES
            if t in present
        }
    finally:
        connection.close()


_INDEX_RE = re.compile(r"^create\s+(unique\s+)?index\s+(?:if\s+not\s+exists\s+)?\S+\s+on\s+", re.I)


def index_signature(sql: str) -> str:
    """An index's definition without its name: UNIQUE, columns or expressions, order, WHERE."""
    text = " ".join(sql.split())
    match = _INDEX_RE.match(text)
    if not match:
        return text.lower()
    rest = text[match.end() :]
    rest = re.sub(r'^"?\w+"?\s*', "", rest)  # the table's name
    return (("unique " if match.group(1) else "") + rest).replace('"', "").lower()


def indexes(path: Path) -> Dict[str, List[str]]:
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        found: Dict[str, List[str]] = {}
        for table, sql in connection.execute(
            "select tbl_name, sql from sqlite_master where type = 'index' and sql is not null"
        ):
            if table in FOUR_TABLES:
                found.setdefault(table, []).append(index_signature(sql))
        return found
    finally:
        connection.close()


# ---------------------------------------------------------------------------------------------
# The panels
# ---------------------------------------------------------------------------------------------


def saved_panels(db: Path) -> List[Dict[str, Any]]:
    connection = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "select id, project_id, name, panels from dashboards order by project_id, name"
        ).fetchall()
    finally:
        connection.close()
    panels: List[Dict[str, Any]] = []
    for dashboard_id, project_id, name, raw in rows:
        for n, panel in enumerate(json.loads(raw) or []):
            panels.append(
                {
                    "id": f"{dashboard_id}#{n}",
                    "project": project_id,
                    "title": f"{name} / {panel.get('title')}",
                    "sql": panel.get("query") or "",
                    "literal": False,
                }
            )
    return panels


def literal_panels(projects: Sequence[str]) -> List[Dict[str, Any]]:
    """Panels with literal dates from 30 days ago to yesterday: B's 3- and 7-day windows split each
    range between live and archive, and A holds both halves live (or in its own archive)."""
    today = datetime.now(timezone.utc).date()
    start, end = str(today - timedelta(days=30)), str(today - timedelta(days=1))
    # Each query's table and date column, so the drive can tell whether a project's archive holds
    # rows in the range (one that holds none cannot answer differently with the archive hidden).
    tables = {
        "spans per day": ("trace_spans", "start_time"),
        "shell spans before the end": ("trace_spans", "start_time"),
        "test results per day and outcome": ("test_history", "recorded_at"),
        "agent output per day and kind": ("agent_outputs", "timestamp"),
    }
    queries = {
        "spans per day": (
            "select date(start_time) as day, count(*) as spans, "
            "round(sum((julianday(end_time) - julianday(start_time)) * 86400), 3) as seconds "
            f"from trace_spans where start_time >= '{start}' and start_time < '{end}' "
            "group by 1 order by 1"
        ),
        "shell spans before the end": (
            "select count(*) as spans from trace_spans "
            f"where start_time < '{end}' and operation = 'execute_tool'"
        ),
        "test results per day and outcome": (
            "select date(recorded_at) as day, outcome, count(*) as results from test_history "
            f"where recorded_at >= '{start}' and recorded_at < '{end}' group by 1, 2 order by 1, 2"
        ),
        "agent output per day and kind": (
            "select date(timestamp) as day, kind, count(*) as lines, sum(length(content)) as chars "
            f"from agent_outputs where timestamp >= '{start}' and timestamp < '{end}' "
            "group by 1, 2 order by 1, 2"
        ),
    }
    return [
        {
            "id": f"literal:{project}:{key}",
            "project": project,
            "title": f"literal {start}..{end} / {key}",
            "sql": sql,
            "literal": True,
            "table": tables[key][0],
            "column": tables[key][1],
            "start": None if key == "shell spans before the end" else start,
            "end": end,
        }
        for project in projects
        for key, sql in queries.items()
    ]


def archived_in_range(folder: Path, panel: Dict[str, Any]) -> int:
    """Rows of a literal panel's table and range held in its project's archive, read-only."""
    path = folder / f"{panel['project']}.history.db"
    if not path.exists():
        return 0
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        if not connection.execute(
            "select 1 from sqlite_master where type = 'table' and name = ?", (panel["table"],)
        ).fetchone():
            return 0
        sql = f"select count(*) from {panel['table']} where {panel['column']} < ?"
        params: List[Any] = [panel["end"]]
        if panel["start"]:
            sql += f" and {panel['column']} >= ?"
            params.append(panel["start"])
        return int(connection.execute(sql, params).fetchone()[0])
    finally:
        connection.close()


def reads_archived(sql: str) -> bool:
    words = set(re.findall(r"[a-z_]+", sql.lower()))
    return bool(words & set(FOUR_TABLES))


def run_panels(db: Path, panels: List[Dict[str, Any]], label: str, scratch: Path) -> Dict[str, Any]:
    """Run *panels* through `run_query` in a scratch Hub process bound to *db*."""
    plan = scratch / f"plan-{label}.json"
    out = scratch / f"out-{label}.json"
    plan.write_text(json.dumps(panels), encoding="utf-8")
    out.unlink(missing_ok=True)
    started = time.perf_counter()
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "--query-runner",
            "--db",
            str(db),
            "--plan",
            str(plan),
            "--out",
            str(out),
            "--scratch",
            str(scratch),
        ],
        cwd=str(REPO / "hub"),
        capture_output=True,
        text=True,
    )
    if result.returncode or not out.exists():
        raise RuntimeError(
            f"query runner on {label} failed ({result.returncode}): "
            + (result.stdout[-400:] + result.stderr[-800:])
        )
    info(f"{len(panels)} panel(s) on {label} in {time.perf_counter() - started:.0f}s")
    return json.loads(out.read_text(encoding="utf-8"))


def query_runner(args: argparse.Namespace) -> int:
    """Child mode: one scratch Hub over --db, every planned panel through run_query."""
    db = args.db.resolve()
    scratch = args.scratch.resolve()
    if db.resolve() == LIVE_DB or not inside(db, scratch):
        raise SystemExit(f"refusing to query {db}: only a copy in the scratch directory")
    home = scratch / "home"
    home.mkdir(exist_ok=True)
    for name in ("HOME", "USERPROFILE"):
        os.environ[name] = str(home)
    for name in list(os.environ):
        if name.startswith("AW_RUN") or name in ("AW_BOOTSTRAP_API_KEY", "AW_HUB_URL"):
            os.environ.pop(name)
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{db.as_posix()}"
    os.environ["HUB_URL"] = "http://127.0.0.1:9"
    sys.path.insert(0, str(REPO / "hub"))
    logging.basicConfig(level=logging.ERROR)
    panels = json.loads(args.plan.read_text(encoding="utf-8"))

    async def run() -> Dict[str, Any]:
        from hub.dashboard_query import QueryRefused, run_query
        from hub.db.engine import engine

        answers: Dict[str, Any] = {}
        for panel in panels:
            started = time.perf_counter()
            try:
                result = await run_query(panel["project"], panel["sql"])
                answers[panel["id"]] = {
                    "ok": True,
                    "columns": result["columns"],
                    "rows": result["rows"],
                    "truncated": result["truncated"],
                    "archive_note": result.get("archive_note"),  # type: ignore[typeddict-item]
                }
            except QueryRefused as refused:
                answers[panel["id"]] = {
                    "ok": False,
                    "code": refused.code,
                    "message": refused.message[:200],
                }
            answers[panel["id"]]["seconds"] = round(time.perf_counter() - started, 3)
        await engine.dispose()
        return answers

    args.out.write_text(json.dumps(asyncio.run(run())), encoding="utf-8")
    return 0


def _norm(value: Any) -> Any:
    # Sums of floats in another row order differ in their last bits; 12 digits are kept.
    return float(f"{value:.12g}") if isinstance(value, float) else value


def rows_of(answer: Dict[str, Any]) -> List[Tuple[Any, ...]]:
    return [tuple(_norm(v) for v in row) for row in answer.get("rows") or []]


def same(one: Dict[str, Any], other: Dict[str, Any]) -> Tuple[bool, str]:
    """Whether two answers hold the same rows; equal rows in another order count, and say so."""
    if not (one.get("ok") and other.get("ok")):
        return False, "not both answered"
    a, b = rows_of(one), rows_of(other)
    if one.get("columns") != other.get("columns"):
        return False, "columns differ"
    if a == b:
        return True, ""
    if Counter(a) == Counter(b):
        return True, "same rows in another order"
    return False, diff(a, b)


def diff(a: List[Tuple[Any, ...]], b: List[Tuple[Any, ...]]) -> str:
    only_a = list((Counter(a) - Counter(b)).elements())
    only_b = list((Counter(b) - Counter(a)).elements())
    return (
        f"{len(a)} vs {len(b)} row(s); {len(only_a)} only in the first, e.g. "
        f"{[list(r) for r in only_a[:2]]}; {len(only_b)} only in the second, e.g. "
        f"{[list(r) for r in only_b[:2]]}"
    )[:600]


# ---------------------------------------------------------------------------------------------
# In-process Hub on B
# ---------------------------------------------------------------------------------------------


class TimedProbe:
    """Samples the loop every 10 ms, keeping when each sample woke and how late."""

    def __init__(self) -> None:
        self.samples: List[Tuple[float, float]] = []
        self._on = True
        self._task: Optional[asyncio.Task] = None

    async def _run(self) -> None:
        while self._on:
            started = time.perf_counter()
            await asyncio.sleep(SAMPLE)
            woke = time.perf_counter()
            self.samples.append((woke, woke - started - SAMPLE))

    async def __aenter__(self) -> "TimedProbe":
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0.03)
        self.samples.clear()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await asyncio.sleep(0.03)
        self._on = False
        if self._task is not None:
            await self._task

    def worst(self, start: float = 0.0, end: float = float("inf")) -> float:
        return max((late for woke, late in self.samples if start <= woke <= end), default=0.0)


class ArchiveTrace:
    """Every statement each connection the pass opens to an archive sends, with when it began:
    `history_archive.Archive.open` is wrapped to set a trace callback on its connection."""

    def __init__(self) -> None:
        self.statements: List[Tuple[float, str, str]] = []  # (at, archive file, sql)
        self._original: Any = None

    def __enter__(self) -> "ArchiveTrace":
        from hub import history_archive

        original = history_archive.Archive.__dict__["open"]
        self._original = original
        trace = self

        def opened(cls: Any, folder: Path, project_id: str, **kwargs: Any) -> Any:
            archive = original.__func__(cls, folder, project_id, **kwargs)
            name = Path(archive.path).name

            def traced(sql: str) -> None:
                trace.statements.append((time.perf_counter(), name, sql))

            archive.connection.set_trace_callback(traced)
            return archive

        history_archive.Archive.open = classmethod(opened)  # type: ignore[method-assign]
        return self

    def __exit__(self, *exc: Any) -> None:
        from hub import history_archive

        history_archive.Archive.open = self._original  # type: ignore[method-assign]

    def builds(self, archive_name: str) -> List[Tuple[float, float, str]]:
        """Each CREATE INDEX sent to *archive_name*: (began, until the next statement, sql)."""
        mine = [(at, sql) for at, name, sql in self.statements if name == archive_name]
        found = []
        for i, (at, sql) in enumerate(mine):
            if re.match(r"\s*create\s+(unique\s+)?index", sql, re.I):
                until = mine[i + 1][0] if i + 1 < len(mine) else time.perf_counter()
                found.append((at, until, sql))
        return found


class Hub:
    """The scratch Hub in this process, bound to copy B."""

    def __init__(self, db: Path, scratch: Path) -> None:
        from hub import history_retention
        from hub.db.engine import engine
        from hub.main import app, freeze_startup_heap

        freeze_startup_heap()
        self.db = db
        self.scratch = scratch
        self.app = app
        self.engine = engine
        self.retention = history_retention
        connection = sqlite3.connect(str(db))
        try:
            self.projects = [
                r[0] for r in connection.execute("select id from projects order by id")
            ]
        finally:
            connection.close()

    def client(self):  # noqa: ANN201
        import httpx

        with contextlib.suppress(ImportError):
            import sniffio  # noqa: F401
        if "sniffio" not in sys.modules:
            sys.modules["sniffio"] = None  # type: ignore[assignment] -- see the sibling drive
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://dashboard-archive-drive.invalid",
            headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
            timeout=300,
        )

    async def set_windows(self, criterion: str) -> None:
        refused: List[str] = []
        async with self.client() as c:
            for project_id in self.projects:
                for kind, (days, act) in B_WINDOWS.items():
                    response = await c.put(
                        f"/api/v1/projects/{project_id}/history/settings/{kind}",
                        json={"window_days": days, "action": act, "confirm_removal": True},
                    )
                    body: Any = None
                    with contextlib.suppress(ValueError):
                        body = response.json()
                    if response.status_code != 200 or not (
                        isinstance(body, dict)
                        and body.get("window_days") == days
                        and body.get("action") == act
                    ):
                        refused.append(f"{project_id}/{kind} -> {response.status_code}")
                response = await c.get(f"/api/v1/projects/{project_id}/history/settings")
                named = ((response.json() or {}).get("archive") or {}).get("path")
                if named and not inside(Path(named), self.scratch):
                    raise SystemExit(f"the Hub names an archive outside the scratch: {named}")
        check(
            criterion,
            "B's windows set through PUT /history/settings",
            not refused,
            ", ".join(f"{k} {d}d {a}" for k, (d, a) in B_WINDOWS.items())
            + (f"; refused: {', '.join(refused[:3])}" if refused else ""),
        )

    async def sweep_once(self) -> int:
        started = time.perf_counter()
        report = await self.retention.sweep(kinds=tuple(B_WINDOWS))
        kinds = [k for per_project in report.values() for k in per_project.values()]
        removed = sum(k.get("removed", 0) for k in kinds)
        stopped = [k.get("stopped") for k in kinds if k.get("stopped")]
        info(
            f"pass: removed {removed} row(s) in {time.perf_counter() - started:.1f}s"
            + (f"; stopped: {stopped}" if stopped else "")
        )
        return removed

    async def sweep_until_idle(self, limit: int = 200) -> Tuple[int, int]:
        passes = removed = 0
        while passes < limit:
            passes += 1
            took = await self.sweep_once()
            removed += took
            if not took:
                break
        return passes, removed


# ---------------------------------------------------------------------------------------------
# The criteria
# ---------------------------------------------------------------------------------------------


async def panels_across_split(hub: Hub, a_db: Path, b_db: Path, scratch: Path) -> None:
    criterion = "drive-panels-across-split"
    print(f"\n== {criterion}", flush=True)
    b_archive = b_db.parent / "archives" / f"{PROJECT}.history.db"
    await hub.set_windows(criterion)
    before = archive_counts(b_archive)
    with ArchiveTrace() as trace:
        async with TimedProbe() as probe:
            passes, removed = await hub.sweep_until_idle()
    await hub.engine.dispose()
    built = trace.builds(b_archive.name)
    info(
        f"{passes} pass(es) on B removed {removed} row(s); worst stall "
        f"{probe.worst() * 1000:.0f} ms; {len(built)} CREATE INDEX sent to B's archive"
    )
    after = archive_counts(b_archive)
    info(f"B's archive rows {before} -> {after}")
    check(
        criterion,
        "the pass moved rows into B's archive",
        removed > 0 and after != before,
        f"{removed} row(s) removed live; archive {sum(before.values())} -> "
        f"{sum(after.values())} row(s)",
    )

    saved = saved_panels(b_db)
    literal = literal_panels(hub.projects)
    panels = saved + literal
    info(
        f"{len(saved)} saved panel(s) over {len({p['project'] for p in saved})} project(s), "
        f"{len(literal)} literal-date panel(s)"
    )

    archives = archive_files(b_db.parent / "archives")
    in_range = {p["id"]: archived_in_range(b_db.parent / "archives", p) for p in literal}
    hashes_before = {p.name: sha256_of(p) for p in archives}
    live_before = await asyncio.to_thread(live_tables_hash, b_db)

    a1 = await asyncio.to_thread(run_panels, a_db, panels, "A1", scratch)
    b1 = await asyncio.to_thread(run_panels, b_db, panels, "B", scratch)
    a2 = await asyncio.to_thread(run_panels, a_db, saved, "A2", scratch)

    # Every panel's time, and the comparison of each.
    lost: List[str] = []
    drifting: List[str] = []
    slow: List[str] = []
    #: In the limit on B, but without the archived rows A's answer has (FR-8: "reading live and
    #: archive"): a B fast only because it never read the archive is not FR-8's behaviour.
    unread: List[str] = []
    excluded: List[str] = []
    compared = 0
    for panel in saved:
        pid = panel["id"]
        one, two, b = a1[pid], a2[pid], b1[pid]
        time_line = f"A {one['seconds']:.2f}s/{two['seconds']:.2f}s  B {b['seconds']:.2f}s" + (
            "" if b.get("ok") else f" ({b.get('code')})"
        )
        info(f"time {time_line:34s} {panel['title'][:90]}")
        if not (one.get("ok") and one["seconds"] <= LIMIT_SECONDS):
            excluded.append(f"{panel['title'][:60]} ({one.get('code')} on A)")
            continue
        compared += 1
        if not (b.get("ok") and b["seconds"] <= LIMIT_SECONDS):
            slow.append(f"{panel['title'][:60]}: {b.get('code') or ''} {b['seconds']:.2f}s on B")
        a_same, a_how = same(one, two)
        if not a_same:
            drifting.append(panel["title"])
            info(f"drifting on A: {panel['title'][:80]}: {a_how}")
        ok1, how1 = same(b, one)
        ok2, _how2 = same(b, two) if two.get("ok") else (False, "")
        if ok1 or ok2:
            if how1:
                info(f"{panel['title'][:80]}: {how1}")
        else:
            lost.append(f"{panel['title'][:70]}: B vs A1 {how1}")
        in_limit = b.get("ok") and b["seconds"] <= LIMIT_SECONDS
        if in_limit and not ((ok1 or ok2) and not b.get("archive_note")):
            note = b.get("archive_note")
            unread.append(
                f"{panel['title'][:60]}: {b['seconds']:.2f}s on B but "
                + (f"archive_note {json.dumps(note)[:80]}" if note else "rows differ from A's")
            )
    for line in excluded:
        info(f"not compared, over the limit or refused on A: {line}")
    for line in lost:
        info(f"differs: {line}")

    literal_bad: List[str] = []
    for panel in literal:
        ok, how = same(b1[panel["id"]], a1[panel["id"]])
        if not ok:
            literal_bad.append(f"{panel['title']}: B vs A {how}")
    for line in literal_bad:
        info(f"differs: {line}")
    check(
        criterion,
        "literal-date panels: identical rows on A and B",
        not literal_bad,
        f"{len(literal) - len(literal_bad)} of {len(literal)} identical",
    )
    check(
        criterion,
        "saved panels: B equals one of its A runs",
        compared > 0 and not lost,
        f"{compared - len(lost)} of {compared} equal; {len(drifting)} drifting on A; "
        f"{len(excluded)} not compared (over the limit or refused on A)",
    )

    # The archive renamed away: the panels over archived tables lose rows and say why.
    over = [p for p in panels if reads_archived(p["sql"])]
    hidden_paths: List[Tuple[Path, Path]] = []
    for archive in archives:
        for part in (archive, Path(f"{archive}-wal"), Path(f"{archive}-shm")):
            if part.exists():
                moved = Path(f"{part}.hidden")
                part.rename(moved)
                hidden_paths.append((moved, part))
    try:
        b_hidden = await asyncio.to_thread(run_panels, b_db, over, "B-hidden", scratch)
    finally:
        for moved, part in hidden_paths:
            moved.rename(part)
    # Only a panel answered both with and without the archive is judged; the others are named.
    answered = [p for p in over if b_hidden[p["id"]].get("ok") and b1[p["id"]].get("ok")]
    for p in over:
        if p not in answered:
            info(
                f"archive hidden, not judged ({b1[p['id']].get('code') or 'answered'} with the "
                f"archive, {b_hidden[p['id']].get('code') or 'answered'} without): "
                f"{p['title'][:80]}"
            )
    without_note = [p["title"] for p in answered if not b_hidden[p["id"]].get("archive_note")]
    unchanged = [p for p in answered if same(b_hidden[p["id"]], b1[p["id"]])[0]]
    # A literal panel whose project's archive holds no rows in its range answers the same with
    # the archive hidden by construction, so it is named rather than judged.
    for p in answered:
        if p["literal"] and not in_range[p["id"]]:
            info(
                f"archive hidden, not judged (its archive holds no rows in range): {p['title'][:80]}"
            )
    literal_answered = [p for p in answered if p["literal"] and in_range[p["id"]]]
    unchanged_literal = [p for p in unchanged if p in literal_answered]
    unchanged_saved = [p for p in unchanged if not p["literal"]]
    saved_answered = [p for p in answered if not p["literal"]]
    for p in unchanged_saved:
        info(f"archive hidden, rows unchanged (all its rows may be live): {p['title'][:90]}")
    check(
        criterion,
        "archive hidden: every panel carries archive_note",
        bool(answered) and not without_note,
        f"{len(answered) - len(without_note)} of {len(answered)} answered panel(s) over "
        "archived tables carry it"
        + (f"; e.g. without: {without_note[0][:70]}" if without_note else ""),
    )
    check(
        criterion,
        "archive hidden: rows differ from B's",
        bool(literal_answered) and not unchanged_literal,
        f"{len(literal_answered) - len(unchanged_literal)} of {len(literal_answered)} "
        f"literal-date panel(s) differ; {len(saved_answered) - len(unchanged_saved)}"
        f" of {len(saved_answered)} saved panel(s) differ",
    )

    hashes_after = {p.name: sha256_of(p) for p in archives}
    live_after = await asyncio.to_thread(live_tables_hash, b_db)
    check(
        criterion,
        "archive SHA-256 unchanged by the queries",
        bool(hashes_before) and hashes_before == hashes_after,
        ", ".join(
            f"{n} {hashes_before[n][:12]} -> {hashes_after.get(n, '?')[:12]}" for n in hashes_before
        ),
    )
    check(
        criterion,
        "B's four live tables unchanged by the queries",
        live_before == live_after,
        f"{live_before[:12]} -> {live_after[:12]}",
    )

    within = "panels-within-limit"
    print(f"\n== {within}", flush=True)
    for line in unread:
        info(f"in the limit without reading the archive: {line}")
    check(
        within,
        "every panel within 10 s on A is within 10 s on B",
        compared > 0 and not slow,
        f"{compared - len(slow)} of {compared} within the limit on B"
        + (f"; over or refused: {'; '.join(slow[:3])}" if slow else ""),
    )
    check(
        within,
        "each in-limit answer on B read live and archive",
        compared > 0 and not unread,
        f"{compared - len(slow) - len(unread)} of {compared - len(slow)} in-limit answer(s) on B "
        "hold A's rows with no archive_note" + (f"; e.g. {unread[0]}" if unread else ""),
    )


async def index_build(hub: Hub, b_db: Path) -> None:
    criterion = "index-build-no-stall"
    print(f"\n== {criterion}", flush=True)
    archive = b_db.parent / "archives" / f"{PROJECT}.history.db"
    size_before = file_size(archive)
    indexed_before = indexes(archive)
    info(
        f"archive {archive.name} before the pass: {size_before[0] / 2**20:.1f} MB "
        f"(+ {size_before[1] / 2**20:.1f} MB WAL), rows {archive_counts(archive)}, "
        f"indexes {sum(len(v) for v in indexed_before.values())}"
    )
    await hub.set_windows(criterion)
    with ArchiveTrace() as trace:
        async with TimedProbe() as probe:
            started = time.perf_counter()
            await hub.sweep_once()
            took = time.perf_counter() - started
    await hub.engine.dispose()
    size_after = file_size(archive)
    built = trace.builds(archive.name)
    info(
        f"archive after the pass: {size_after[0] / 2**20:.1f} MB "
        f"(+ {size_after[1] / 2**20:.1f} MB WAL), rows {archive_counts(archive)}; pass {took:.1f}s, "
        f"worst stall over the whole pass {probe.worst() * 1000:.0f} ms"
    )
    for at, until, sql in built:
        info(f"  {until - at:6.2f}s  {' '.join(sql.split())[:110]}")
    if built:
        start, end = built[0][0], max(until for _at, until, _sql in built)
        seconds = end - start
        stall = probe.worst(start, end + STALL_TAIL_SECONDS)
        info(
            f"index build {seconds:.2f}s, {len(built)} CREATE INDEX; worst stall in it "
            f"{stall * 1000:.0f} ms over {len([s for s in probe.samples if start <= s[0] <= end])} "
            "sample(s)"
        )
        observed = seconds >= BUILD_MIN_SECONDS
        check(
            criterion,
            "the build lasts at least 200 ms",
            observed,
            f"{seconds * 1000:.0f} ms" + ("" if observed else " -- FAIL: unobserved"),
        )
        check(
            criterion,
            "loop-lag probe: no stall over 100 ms in the build",
            observed and stall * 1000 <= STALL_LIMIT_MS,
            f"worst {stall * 1000:.1f} ms",
        )
    else:
        appeared = sum(len(v) for v in indexes(archive).values()) - sum(
            len(v) for v in indexed_before.values()
        )
        check(
            criterion,
            "the build lasts at least 200 ms",
            False,
            "FAIL: unobserved -- the pass sent no CREATE INDEX to the archive"
            + (
                f" on a connection the drive traces ({appeared} index(es) appeared anyway)"
                if appeared
                else ""
            ),
        )
        check(
            criterion,
            "loop-lag probe: no stall over 100 ms in the build",
            False,
            "no build to measure",
        )
    info(
        f"archive size {size_before[0]} -> {size_after[0]} bytes "
        f"({(size_after[0] - size_before[0]) / 2**20:+.1f} MB)"
    )

    matches = "indexes-match-live"
    print(f"\n== {matches} (drive side; the pytest covers the lock)", flush=True)
    live = indexes(b_db)
    archived = indexes(archive)
    connection = sqlite3.connect(f"file:{archive.as_posix()}?mode=ro", uri=True)
    try:
        present = {r[0] for r in connection.execute("select name from sqlite_master")}
    finally:
        connection.close()
    missing = [
        f"{table}: {sig}"
        for table in FOUR_TABLES
        if table in present
        for sig in live.get(table, [])
        if sig not in archived.get(table, [])
    ]
    wanted = sum(len(live.get(t, [])) for t in FOUR_TABLES if t in present)
    check(
        matches,
        "each live index has its archive twin",
        wanted > 0 and not missing,
        f"{wanted - len(missing)} of {wanted} live index(es) over the archive's "
        f"{len([t for t in FOUR_TABLES if t in present])} table(s)"
        + (f"; e.g. missing {missing[0][:90]}" if missing else ""),
    )


# ---------------------------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------------------------


def prepare(args: argparse.Namespace, scratch: Path, criteria: List[str]) -> Optional[int]:
    """Copy the source and its archives into A and B; None when ready, else the exit status."""
    source = args.source.resolve()
    folder = (args.archives or source.parent / "archives").resolve()
    if source == LIVE_DB:
        raise SystemExit(
            f"refusing to use the live operator database {LIVE_DB} as a source: run "
            "--make-copy <dir> first and pass <dir>/agentweave.db"
        )
    if folder == LIVE_ARCHIVES:
        raise SystemExit(f"refusing to use the operator's live archive folder {folder}: copy it")
    if not source.exists():
        return stop_with(criteria, f"FAIL: no such source database: {source}")
    project_archive = folder / f"{PROJECT}.history.db"
    if not project_archive.exists():
        return stop_with(criteria, f"FAIL: the source's archive is missing: {project_archive}")
    started = time.perf_counter()
    base = scratch / "base.db"
    copy_database(source, base, scratch)
    had, now, took = migrate_to_head(base)
    info(
        f"backup-API copy of {source} ({base.stat().st_size / 2**20:.0f} MB) migrated "
        f"{had} -> {now} in {took:.1f}s"
    )
    disable_background_work(base)
    # --index-build works on B alone; the panels compare A with B.
    for name in ("B",) if args.index_build else ("A", "B"):
        target = scratch / name
        (target / "archives").mkdir(parents=True, exist_ok=True)
        for old in (target / "archives").glob("*.history.db*"):
            old.unlink()
        copy_database(base, target / "agentweave.db", scratch)
        for path in archive_files(folder):
            backup(path, target / "archives" / path.name)
    base.unlink()
    info(
        f"copies {'B' if args.index_build else 'A and B'}, each with {len(archive_files(folder))} archive(s), in "
        f"{time.perf_counter() - started:.0f}s; {PROJECT}'s archive "
        f"{project_archive.stat().st_size / 2**20:.0f} MB"
    )
    return None


async def main(args: argparse.Namespace, scratch: Path, criteria: List[str]) -> int:
    a_db, b_db = scratch / "A" / "agentweave.db", scratch / "B" / "agentweave.db"
    hub = Hub(b_db, scratch)
    info(
        f"scratch Hub on {b_db} (in process, no socket, lifespan off)"
        + ("" if args.index_build else f"; A is {a_db}")
    )
    crashed: Dict[str, str] = {}
    try:
        if args.index_build:
            await index_build(hub, b_db)
        else:
            await panels_across_split(hub, a_db, b_db, scratch)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 -- reported as not reached
        traceback.print_exc()
        reached = {r["criterion"] for r in RESULTS}
        for criterion in criteria:
            if criterion not in reached or criterion == criteria[0]:
                crashed[criterion] = f"{type(exc).__name__}: {str(exc)[:160]}"
    await hub.engine.dispose()
    return summarise(criteria, crashed)


def entry() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, help="a backup-API copy of the operator's database")
    parser.add_argument("--archives", type=Path, help="the source's archive folder")
    parser.add_argument(
        "--scratch", type=Path, default=Path(tempfile.gettempdir()) / "aw-dashboard-archive"
    )
    parser.add_argument("--index-build", action="store_true", help="run index-build-no-stall")
    parser.add_argument("--make-copy", type=Path, help="copy the live database and archives here")
    parser.add_argument("--query-runner", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--db", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--plan", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--out", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.query_runner:
        return query_runner(args)
    if args.make_copy:
        return make_copy(args.make_copy)
    if args.source is None:
        parser.error("--source is required (or --make-copy <dir> to take one)")

    criteria = (
        ["index-build-no-stall", "indexes-match-live"]
        if args.index_build
        else ["drive-panels-across-split", "panels-within-limit"]
    )
    scratch = args.scratch.resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    stopped = prepare(args, scratch, criteria)
    if stopped is not None:
        return stopped

    home = scratch / "home"
    home.mkdir(exist_ok=True)
    for name in ("HOME", "USERPROFILE"):
        os.environ[name] = str(home)
    for name in list(os.environ):
        if name.startswith("AW_RUN") or name in ("AW_BOOTSTRAP_API_KEY", "AW_HUB_URL"):
            os.environ.pop(name)
    os.environ["DATABASE_URL"] = (
        f"sqlite+aiosqlite:///{(scratch / 'B' / 'agentweave.db').as_posix()}"
    )
    os.environ["HUB_URL"] = "http://127.0.0.1:9"
    sys.path.insert(0, str(REPO / "hub"))
    logging.basicConfig(level=logging.ERROR)
    return asyncio.run(main(args, scratch, criteria))


if __name__ == "__main__":
    sys.exit(entry())
