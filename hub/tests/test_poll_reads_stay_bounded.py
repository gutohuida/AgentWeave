"""`GET /loops` and `GET /tasks` cost what their page holds, not what history holds (HSB-8).

On a copy of the operator's database both were the slowest reads of the dashboard's poll burst
(`hub-responsiveness-under-agent-load`, `history-stays-bounded` FR-11), each for a reason one of
these tests pins:

* the attendance read behind `GET /loops` walked every inbound queue entry ever recorded, its
  content included (~27 MB), to find the handful in one state;
* `GET /tasks` read each build of the page one statement at a time, twice;
* the check state of each task read every check run of the page whole, results and all, to show
  only the newest.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from hub import db_maintenance
from hub.db.engine import async_session_factory, engine
from hub.db.models import Build, InboundQueueEntry, Task, TaskCheckRun
from hub.run_task_binding import task_attendance
from hub.task_stage import check_states

from .conftest import TEST_PROJECT_ID

pytestmark = pytest.mark.asyncio

BASE = f"/api/v1/projects/{TEST_PROJECT_ID}"
NOW = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)


class _Statements:
    """Every statement the engine runs while open, with its parameters."""

    def __init__(self) -> None:
        self.seen: list = []

    def _record(self, conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        self.seen.append((statement, parameters))

    def __enter__(self) -> "_Statements":
        event.listen(engine.sync_engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *exc) -> None:  # noqa: ANN002
        event.remove(engine.sync_engine, "before_cursor_execute", self._record)

    def reading(self, table: str) -> list:
        return [(s, p) for s, p in self.seen if f"FROM {table}" in s and s.startswith("SELECT")]


#: `sqlite_stat1` for `inbound_queue_entries` on the operator's database (2026-11-28 copy): ~4,700
#: entries, ~500 a project, ~200 an agent of one.
OPERATOR_QUEUE_STATISTICS = {
    "ix_inbound_queue_project_agent_state_arrival": "4756 501 201 201 1",
    "ix_inbound_queue_delivered_run": "5460 1",
    "ix_inbound_queue_conversation_state": "4738 2 2 1",
    "sqlite_autoindex_inbound_queue_entries_1": "4530 1",
}


async def _plan(statement: str, parameters) -> list:  # noqa: ANN001
    async with engine.connect() as conn:
        await conn.exec_driver_sql("ANALYZE sqlite_schema")  # reload the statistics
        rows = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
        return [row[3] for row in rows]


async def test_attendance_finds_queued_input_through_an_index_not_a_table_walk(app) -> None:
    async with async_session_factory() as db:
        for i, state in enumerate(["delivered"] * 6 + ["queued", "withdrawn"]):
            db.add(
                InboundQueueEntry(
                    id=f"iq-bounded-{i}",
                    project_id=TEST_PROJECT_ID,
                    agent="builder",
                    origin_type="operator",
                    content="x" * 200,
                    hop_depth=0,
                    state=state,
                    task_id="task-bounded",
                    abandoned_reason="gave up" if state == "withdrawn" else None,
                )
            )
        await db.commit()
    # The plan follows the statistics the daily refresh (`db_maintenance`) records, so these are the
    # operator's database's own for this table, the figures it chose the walk under.
    await db_maintenance.refresh_statistics()
    async with engine.begin() as conn:
        await conn.exec_driver_sql("DELETE FROM sqlite_stat1 WHERE tbl = 'inbound_queue_entries'")
        for index, stat in OPERATOR_QUEUE_STATISTICS.items():
            await conn.exec_driver_sql(
                "INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES ('inbound_queue_entries', ?, ?)",
                (index, stat),
            )

    with _Statements() as statements:
        async with async_session_factory() as db:
            await task_attendance(db, TEST_PROJECT_ID, running={})
    reads = statements.reading("inbound_queue_entries")
    assert len(reads) == 2, reads  # the queued input, and the standing abandonments
    for statement, parameters in reads:
        plan = await _plan(statement, parameters)
        # The bare `ORDER BY sequence` is the rowid, and SQLite chose to walk the whole table in
        # that order rather than search one state and sort the few rows it finds.
        assert not any(line.startswith("SCAN inbound_queue_entries") for line in plan), plan


async def _seed_build_tasks(builds: int, tasks_each: int) -> None:
    async with async_session_factory() as db:
        for b in range(builds):
            db.add(
                Build(
                    id=f"build-bounded-{b}",
                    project_id=TEST_PROJECT_ID,
                    document_id=f"spdoc-bounded-{b}",
                    state="running",
                    driver="flow",
                    level="reviewed",
                    builders=[],
                    reviewers=[],
                    landing="main",
                    # Each task named with no checker of its own: it takes the build's default.
                    people={
                        "checker": "QA",
                        "tasks": {f"task-bounded-{b}-{t}": {} for t in range(tasks_each)},
                    },
                )
            )
        await db.flush()
        for b in range(builds):
            for t in range(tasks_each):
                db.add(
                    Task(
                        id=f"task-bounded-{b}-{t}",
                        project_id=TEST_PROJECT_ID,
                        title=f"bounded {b}.{t}",
                        status="pending",
                        build_id=f"build-bounded-{b}",
                        created_at=NOW + timedelta(seconds=b * tasks_each + t),
                    )
                )
        await db.commit()


async def test_a_task_page_reads_its_builds_in_one_statement(app, auth_headers) -> None:
    await _seed_build_tasks(builds=4, tasks_each=2)
    with _Statements() as statements:
        response = await app.get(f"{BASE}/tasks", headers=auth_headers)
    assert response.status_code == 200, response.text
    tasks = [t for t in response.json()["tasks"] if t["id"].startswith("task-bounded-")]
    assert len(tasks) == 8
    # Read before this, every build of the page was read on its own, once for the checkers and once
    # again for the default marks: nine statements for four builds.
    by_id = [s for s, _ in statements.reading("builds") if "WHERE builds.id IN" in s]
    one_at_a_time = [s for s, _ in statements.reading("builds") if "WHERE builds.id = ?" in s]
    assert len(by_id) == 1 and not one_at_a_time, statements.reading("builds")
    assert {t["checker"] for t in tasks} == {"QA"}
    assert all(t["checker_by_default"] for t in tasks)


async def test_a_tasks_check_state_reads_only_the_run_it_shows(app) -> None:
    async with async_session_factory() as db:
        db.add(
            Task(id="task-bounded-checks", project_id=TEST_PROJECT_ID, title="t", status="pending")
        )
        await db.flush()
        for i, state in enumerate(["passed", "failed", "passed", "failed"]):
            db.add(
                TaskCheckRun(
                    id=f"chk-bounded-{i}",
                    project_id=TEST_PROJECT_ID,
                    task_id="task-bounded-checks",
                    main_sha="a" * 40,
                    target_shas=[],
                    state=state,
                    results=[{"name": "lint", "exit_code": 1 if state == "failed" else 0}],
                    started_at=NOW + timedelta(minutes=i),
                )
            )
        await db.commit()

    loaded: list = []

    def _on_load(target, context) -> None:  # noqa: ANN001
        loaded.append(target.id)

    event.listen(TaskCheckRun, "load", _on_load)
    try:
        async with async_session_factory() as db:
            states = await check_states(
                db, [("task-bounded-checks", "pending")], project_id=TEST_PROJECT_ID
            )
    finally:
        event.remove(TaskCheckRun, "load", _on_load)
    # The newest run is the one shown; the three before it are never read whole.
    assert states["task-bounded-checks"]["state"] == "failed"
    assert loaded == ["chk-bounded-3"], loaded
