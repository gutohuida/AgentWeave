"""Parallel tasks see what their siblings changed (`parallel-tasks-see-what-their-siblings-changed`).

Task `declared-files-and-record`: FR-1 (a task keeps the files its spec task declared, and
`get_task` shows them) and FR-2 (a builder's briefing names the running tasks whose declared files
overlap its own, as a prediction, and nothing waits on it), with the `task_collisions` record and
its dashboard exposure (FR-9's table). Later tasks of the slice add their tests here.

The briefings are composed by the real functions both start paths call: the flow's
`scheduler._compose_loop_briefing`, and the queue entry `assigned_task_start` writes when the
operator moves a task to `assigned` (read back from the inbound queue the turn scheduler starts
from).
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from hub import dashboard_query, scheduler, sibling_awareness, spec_tasks, turn_scheduler
from hub.agent_auth import hash_run_token
from hub.db.engine import async_session_factory
from hub.db.models import (
    Agent,
    AIJob,
    InboundQueueEntry,
    Loop,
    Run,
    SpecDocument,
    Task,
    TaskCollision,
)
from hub.spec_lifecycle import Actor

pytestmark = pytest.mark.asyncio

PROJECT = "proj-test"
TASKS = f"/api/v1/projects/{PROJECT}/tasks"
AGENT_TASKS = "/api/v1/agent-actions/tasks/{}"
ACTOR = Actor(kind="operator", name="operator")
WORKER = "worker"


# ---------------------------------------------------------------------------
# FR-1: files-carried-to-task
# ---------------------------------------------------------------------------


async def test_files_carried_to_task_and_shown_by_get_task(app, auth_headers):
    payload = {
        "tasks": [
            {"key": "with-files", "title": "Edit a and pkg", "files": ["a.py", "pkg/"]},
            {"key": "without-files", "title": "Edit something"},
        ]
    }
    async with async_session_factory() as db:
        document = SpecDocument(
            id="doc-sib-files",
            project_id=PROJECT,
            path="spec/changes/sib-files/spec.json",
            title="Siblings files",
            phase="approved",
            kind="change-spec",
        )
        db.add(document)
        await db.commit()
        created = await spec_tasks.materialise(db, document, payload, actor=ACTOR)
        await db.commit()
    by_key = {task.spec_task_key: task.id for task in created}
    assert set(by_key) == {"with-files", "without-files"}

    first = await app.get(f"{TASKS}/{by_key['with-files']}", headers=auth_headers)
    second = await app.get(f"{TASKS}/{by_key['without-files']}", headers=auth_headers)
    assert first.status_code == 200, first.text
    assert first.json()["files"] == ["a.py", "pkg/"]
    assert second.json()["files"] == []

    # The MCP `get_task` tool proxies the agent route; it answers the same field.
    async with async_session_factory() as db:
        db.add(
            Run(
                id="run-sib-reader",
                project_id=PROJECT,
                agent="reader",
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token("aw_run_sib-reader"),
            )
        )
        await db.commit()
    agent = await app.get(
        AGENT_TASKS.format(by_key["with-files"]),
        headers={"Authorization": "Bearer aw_run_sib-reader"},
    )
    assert agent.status_code == 200, agent.text
    assert agent.json()["files"] == ["a.py", "pkg/"]


async def test_files_carried_refreshes_an_open_task_on_reapproval():
    """A re-approval that changes a declared task's files brings the open task up to date."""
    async with async_session_factory() as db:
        document = SpecDocument(
            id="doc-sib-refresh",
            project_id=PROJECT,
            path="spec/changes/sib-refresh/spec.json",
            title="Siblings refresh",
            phase="approved",
            kind="change-spec",
        )
        db.add(document)
        await db.commit()
        [task] = await spec_tasks.materialise(
            db, document, {"tasks": [{"key": "k", "title": "T", "files": ["a.py"]}]}, actor=ACTOR
        )
        await db.commit()
        await spec_tasks.materialise(
            db,
            document,
            {"tasks": [{"key": "k", "title": "T", "files": ["a.py", "b.py"]}]},
            actor=ACTOR,
        )
        await db.commit()
        fresh = await db.get(Task, task.id)
        await db.refresh(fresh)
        assert fresh.declared_files == ["a.py", "b.py"]


# ---------------------------------------------------------------------------
# FR-2: predicted-overlap-in-briefing
# ---------------------------------------------------------------------------


async def _flow(db, suffix):
    job = AIJob(
        id=f"job-sib-{suffix}",
        project_id=PROJECT,
        name=f"Siblings {suffix}",
        agent=WORKER,
        message="work the queue",
        cron="*/5 * * * *",
        session_mode="new",
        enabled=True,
    )
    db.add(job)
    db.add(
        SpecDocument(
            id=f"doc-sib-{suffix}",
            project_id=PROJECT,
            path=f"spec/changes/sib-{suffix}/spec.json",
            title=f"Siblings {suffix}",
            phase="approved",
            kind="change-spec",
        )
    )
    await db.commit()
    loop = Loop(
        id=f"loop-sib-{suffix}",
        project_id=PROJECT,
        job_id=job.id,
        purpose="siblings",
        spec_document_id=f"doc-sib-{suffix}",
    )
    db.add(loop)
    await db.commit()
    return loop


def _task(rid, files, *, status, loop_id=None, assignee=WORKER):
    return Task(
        id=f"task-sib-{rid.lower()}",
        readable_id=rid,
        project_id=PROJECT,
        title=f"Work {rid}",
        description="Do the work.",
        status=status,
        assignee=assignee,
        loop_id=loop_id,
        declared_files=files,
    )


async def _flow_briefing(loop_id, task_id):
    async with async_session_factory() as db:
        loop = await db.get(Loop, loop_id)
        task = await db.get(Task, task_id)
        startable, refusal = await scheduler.candidate_is_startable(db, task)
        text = await scheduler._compose_loop_briefing(
            db, loop, task, None, is_review=False, agent=WORKER
        )
        await db.commit()
    return startable, refusal, text


async def _rows(task_id):
    async with async_session_factory() as db:
        return list(
            (
                await db.execute(
                    select(TaskCollision)
                    .where(TaskCollision.task_id == task_id)
                    .order_by(TaskCollision.sequence)
                )
            )
            .scalars()
            .all()
        )


async def test_predicted_overlap_in_flow_briefing(app):
    async with async_session_factory() as db:
        loop = await _flow(db, "flow")
        db.add(_task("SIB-1", ["x.py"], status="in_progress", loop_id=loop.id))
        db.add(_task("SIB-2", ["x.py", "y.py"], status="assigned", loop_id=loop.id))
        db.add(_task("SIB-3", ["z.py"], status="assigned", loop_id=loop.id))
        await db.commit()

    startable, refusal, text = await _flow_briefing("loop-sib-flow", "task-sib-sib-2")
    assert startable, f"a predicted overlap never holds a task back: {refusal}"
    assert "## Sibling work" in text
    assert "Predicted by the spec: SIB-1 also expects to edit x.py." in text
    assert "y.py" not in text.split("## Sibling work", 1)[1].split("\n\n", 2)[2].split("\n")[0]

    [row] = await _rows("task-sib-sib-2")
    assert (row.kind, row.other_task_id, row.paths) == (
        "predicted_overlap",
        "task-sib-sib-1",
        ["x.py"],
    )
    assert row.id.startswith("tcol-") and row.project_id == PROJECT and row.created_at

    # Composed again with nothing changed, the record is not doubled.
    await _flow_briefing("loop-sib-flow", "task-sib-sib-2")
    assert len(await _rows("task-sib-sib-2")) == 1

    startable, _, other = await _flow_briefing("loop-sib-flow", "task-sib-sib-3")
    assert startable
    assert "Predicted by the spec" not in other and "## Sibling work" not in other
    assert await _rows("task-sib-sib-3") == []


async def test_predicted_overlap_names_only_running_siblings(app):
    """Handed-in and not-yet-started tasks are not running siblings; `revision_needed` is."""
    async with async_session_factory() as db:
        loop = await _flow(db, "status")
        db.add(_task("SIB-11", ["x.py"], status="completed", loop_id=loop.id))
        db.add(_task("SIB-12", ["x.py"], status="under_review", loop_id=loop.id))
        db.add(_task("SIB-13", ["x.py"], status="assigned", loop_id=loop.id))
        db.add(_task("SIB-14", ["pkg/"], status="revision_needed", loop_id=loop.id))
        db.add(_task("SIB-15", ["x.py", "pkg/mod.py"], status="assigned", loop_id=loop.id))
        await db.commit()

    _, _, text = await _flow_briefing("loop-sib-status", "task-sib-sib-15")
    assert "Predicted by the spec: SIB-14 also expects to edit pkg/mod.py." in text
    for rid in ("SIB-11", "SIB-12", "SIB-13"):
        assert rid not in text


async def test_predicted_overlap_in_a_task_started_by_hand(app, auth_headers, monkeypatch):
    async def _no_turn(project_id, agent):
        return None

    monkeypatch.setattr(turn_scheduler, "schedule_accepted", _no_turn)
    async with async_session_factory() as db:
        db.add(Agent(id="ag-sib-worker", project_id=PROJECT, name=WORKER))
        db.add(_task("SIB-21", ["x.py"], status="in_progress", assignee="other"))
        db.add(_task("SIB-22", ["x.py", "y.py"], status="pending"))
        db.add(_task("SIB-23", ["z.py"], status="pending"))
        await db.commit()

    from hub import assigned_task_start

    for task_id in ("task-sib-sib-22", "task-sib-sib-23"):
        moved = await app.patch(
            f"{TASKS}/{task_id}", json={"status": "assigned"}, headers=auth_headers
        )
        assert moved.status_code == 200, moved.text
    await assigned_task_start.settled()

    async with async_session_factory() as db:
        entries = {
            entry.task_id: entry.content
            for entry in (
                await db.execute(
                    select(InboundQueueEntry).where(
                        InboundQueueEntry.task_id.in_(["task-sib-sib-22", "task-sib-sib-23"])
                    )
                )
            ).scalars()
        }
    assert set(entries) == {"task-sib-sib-22", "task-sib-sib-23"}, "both start; nothing waits"
    assert "Predicted by the spec: SIB-21 also expects to edit x.py." in entries["task-sib-sib-22"]
    assert "Predicted by the spec" not in entries["task-sib-sib-23"]
    [row] = await _rows("task-sib-sib-22")
    assert (row.kind, row.other_task_id) == ("predicted_overlap", "task-sib-sib-21")


async def test_predicted_overlap_paths_match_files_and_directories():
    assert sibling_awareness.overlapping_paths(["x.py", "y.py"], ["x.py"]) == ["x.py"]
    assert sibling_awareness.overlapping_paths(["pkg/"], ["pkg/a.py", "other.py"]) == ["pkg/a.py"]
    assert sibling_awareness.overlapping_paths(
        ["hub/migrations/versions"], ["hub/migrations/"]
    ) == ["hub/migrations/versions"]
    assert sibling_awareness.overlapping_paths(["pkg2/a.py"], ["pkg/"]) == []
    assert sibling_awareness.overlapping_paths([], ["x.py"]) == [], "unknown is not an overlap"


# ---------------------------------------------------------------------------
# FR-9 (this task's part): the record is queryable
# ---------------------------------------------------------------------------


async def test_collisions_recorded_table_is_dashboard_queryable(app):
    assert "task_collisions" in dashboard_query.exposed_table_names()
    reference = dashboard_query.query_reference(["task_collisions"])
    [table] = [t for t in reference["tables"] if t["name"] == "task_collisions"]
    columns = {c["name"]: c["meaning"] for c in table["columns"]}
    for name in ("kind", "task_id", "other_task_id", "paths", "commit_sha", "created_at"):
        assert name in columns
    assert "predicted_overlap" in columns["kind"]

    async with async_session_factory() as db:
        db.add(
            sibling_awareness.new_row(
                project_id=PROJECT,
                kind="conflict",
                task_id="task-a",
                other_task_id="task-b",
                paths=["x.py"],
            )
        )
        await db.commit()
    result = await dashboard_query.run_query(
        PROJECT, "select kind, task_id, other_task_id, paths, created_at from task_collisions"
    )
    assert [row[:3] for row in result["rows"]] == [["conflict", "task-a", "task-b"]]
    assert result["rows"][0][4]

    with pytest.raises(ValueError):
        sibling_awareness.new_row(project_id=PROJECT, kind="bogus", task_id="task-a")
