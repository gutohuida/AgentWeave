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


# ---------------------------------------------------------------------------
# FR-3 and FR-4: turn_end_comparison and next_turn_collisions
# ---------------------------------------------------------------------------

import subprocess  # noqa: E402

from hub import worktrees  # noqa: E402

X_BASE = "line1\nshared = 0\nline3\n"
Y_BASE = "def one():\n    return 1\n\n\ndef two():\n    return 2\n"


def _git(root, *args):
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def _branch(root, name, files):
    """A branch off main whose tip changes *files*, made without touching the main checkout."""
    _git(root, "checkout", "-q", "-b", name, "main")
    for path, text in files.items():
        (root / path).write_text(text)
        _git(root, "add", path)
    _git(root, "commit", "-q", "-m", name)
    _git(root, "checkout", "-q", "main")


def _collision_repo(root):
    _git(root, "init", "-q", "-b", "main")
    (root / "x.py").write_text(X_BASE)
    (root / "y.py").write_text(Y_BASE)
    (root / "z.py").write_text("z = 0\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    _branch(
        root,
        worktrees.task_branch_name("task-aaaaaaaaaaaa"),
        {"x.py": X_BASE.replace("0", "A"), "y.py": Y_BASE.replace("return 1", "return 'A'")},
    )
    _branch(
        root,
        worktrees.task_branch_name("task-bbbbbbbbbbbb"),
        {"x.py": X_BASE.replace("0", "B"), "y.py": Y_BASE.replace("return 2", "return 'B'")},
    )
    _branch(root, worktrees.task_branch_name("task-cccccccccccc"), {"z.py": "z = 'C'\n"})


def _running(letter, status="in_progress", loop_id=None):
    task = _task(f"SIB-{letter}", [], status=status, loop_id=loop_id)
    task.id = f"task-{letter.lower() * 12}"
    return task


async def _seed(db, loop_id=None, a_status="in_progress"):
    db.add(_running("A", a_status, loop_id))
    db.add(_running("B", "in_progress", loop_id))
    db.add(_running("C", "in_progress", loop_id))
    db.add(
        Run(
            id="run-sib-b",
            project_id=PROJECT,
            agent=WORKER,
            status="completed",
            task_id="task-bbbbbbbbbbbb",
            turn_depth=0,
            capability_token_hash=hash_run_token("aw_run_sib-b"),
        )
    )
    await db.commit()


async def test_turn_end_comparison_records_overlap_and_conflict(app, tmp_path):
    _collision_repo(tmp_path)
    heads = {b: _git(tmp_path, "rev-parse", b) for b in ("main", "HEAD")}
    async with async_session_factory() as db:
        await _seed(db)

    sibling_awareness.schedule_turn_end_comparison("run-sib-b")
    await sibling_awareness.wait_for_pending()

    rows = await _rows("task-bbbbbbbbbbbb")
    by_kind = {(r.kind, r.other_task_id): r for r in rows}
    assert by_kind[("overlap", "task-aaaaaaaaaaaa")].paths == ["x.py", "y.py"]
    assert by_kind[("conflict", "task-aaaaaaaaaaaa")].paths == ["x.py"]
    assert all(r.other_task_id != "task-cccccccccccc" for r in rows), "C shares no file with B"
    assert {r.run_id for r in rows} == {"run-sib-b"}
    # Nothing in any checkout moved: the comparison reads objects only.
    assert heads == {b: _git(tmp_path, "rev-parse", b) for b in ("main", "HEAD")}
    assert _git(tmp_path, "status", "--porcelain") == ""

    # Running it again records nothing new: only a changed result is a row.
    await sibling_awareness.compare_at_turn_end("run-sib-b")
    assert len(await _rows("task-bbbbbbbbbbbb")) == len(rows)


async def test_turn_end_comparison_skips_a_task_that_is_not_running(app, tmp_path):
    _collision_repo(tmp_path)
    async with async_session_factory() as db:
        await _seed(db)
        (await db.get(Task, "task-bbbbbbbbbbbb")).status = "under_review"
        await db.commit()
    await sibling_awareness.compare_at_turn_end("run-sib-b")
    assert await _rows("task-bbbbbbbbbbbb") == []


async def _hand_briefing(app, auth_headers, monkeypatch):
    async def _no_turn(project_id, agent):
        return None

    monkeypatch.setattr(turn_scheduler, "schedule_accepted", _no_turn)
    from hub import assigned_task_start

    async with async_session_factory() as db:
        db.add(Agent(id="ag-sib-worker", project_id=PROJECT, name=WORKER))
        b = await db.get(Task, "task-bbbbbbbbbbbb")
        b.status, b.loop_id = "pending", None  # started by hand: in no flow
        await db.commit()
    moved = await app.patch(
        f"{TASKS}/task-bbbbbbbbbbbb", json={"status": "assigned"}, headers=auth_headers
    )
    assert moved.status_code == 200, moved.text
    await assigned_task_start.settled()
    async with async_session_factory() as db:
        entry = (
            await db.execute(
                select(InboundQueueEntry).where(InboundQueueEntry.task_id == "task-bbbbbbbbbbbb")
            )
        ).scalar_one()
    return entry.content


@pytest.mark.parametrize("a_status", ["in_progress", "completed"])
async def test_next_turn_collisions_in_both_briefings(
    app, auth_headers, tmp_path, monkeypatch, a_status
):
    _collision_repo(tmp_path)
    async with async_session_factory() as db:
        loop = await _flow(db, f"nt-{a_status}")
        await _seed(db, loop.id, a_status)

    _, _, flow_text = await _flow_briefing(f"loop-sib-nt-{a_status}", "task-bbbbbbbbbbbb")
    # B is in_progress in the flow; the hand-started path moves it to assigned first.
    hand_text = await _hand_briefing(app, auth_headers, monkeypatch)

    for text in (flow_text, hand_text):
        if a_status == "in_progress":
            assert "Conflicts with SIB-A (in_progress): x.py." in text
            assert "Overlaps SIB-A (merges cleanly): y.py." in text
            assert "SIB-C" not in text
            assert text.index("Conflicts with") < text.index("Overlaps")
        else:
            assert "SIB-A" not in text, "a sibling handed in is not a running sibling"


# ---------------------------------------------------------------------------
# FR-5 and FR-6: hand_in_refused, queued_and_pr_branch, clean_overlap_hand_in
# ---------------------------------------------------------------------------

from hub import project_checks, pull_requests  # noqa: E402
from hub.db.models import Build, Project, TaskLanding, TaskTransition  # noqa: E402

from .test_review_turn import _roster  # noqa: E402

TASK_A = "task-aaaaaaaaaaaa"
TASK_B = "task-bbbbbbbbbbbb"


@pytest.fixture
def no_check_run(monkeypatch):
    """Records each fast-check run a completion asks for; a refused hand-in asks for none."""
    started = []

    async def fast_checks(session, task, agent):
        started.append(task.id)
        return project_checks.ChecksSkipped("stubbed")

    monkeypatch.setattr(project_checks, "fast_checks_at_completion", fast_checks)
    return started


def _hand_in_repo(root, a_files, b_files):
    """main holding x.py and y.py; A's and B's task branches off it, each changing its files.
    Answers A's tip."""
    _git(root, "init", "-q", "-b", "main")
    (root / "x.py").write_text(X_BASE)
    (root / "y.py").write_text(Y_BASE)
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    _branch(root, worktrees.task_branch_name(TASK_A), a_files)
    _branch(root, worktrees.task_branch_name(TASK_B), b_files)
    return _git(root, "rev-parse", worktrees.task_branch_name(TASK_A))


def _land(root, onto, sha):
    """Merge *sha* into branch *onto*, as a landing does, and come back to main."""
    _git(root, "checkout", "-q", onto)
    _git(root, "merge", "-q", "--no-ff", "-m", f"Land {sha[:12]}", sha)
    _git(root, "checkout", "-q", "main")


async def _hand_in_tasks(app, auth_headers, bind_runner, a_sha, *, landing_state, build=None):
    """Task A approved with one landing in *landing_state*; task B running, its builder's run
    holding it. Answers the builder's headers."""
    await _roster(app, auth_headers, bind_runner, "Developer", "QA")
    async with async_session_factory() as db:
        (await db.get(Project, PROJECT)).main_branch = "main"
        if build is not None:
            db.add(
                Build(
                    id=build,
                    project_id=PROJECT,
                    document_id="doc-sib-pr",
                    driver="flow",
                    level="reviewed",
                    landing="pull_request",
                )
            )
        for task_id, rid, status in (
            (TASK_A, "SIB-A", "approved"),
            (TASK_B, "SIB-B", "in_progress"),
        ):
            db.add(
                Task(
                    id=task_id,
                    readable_id=rid,
                    project_id=PROJECT,
                    title=f"Work {rid}",
                    status=status,
                    assignee="Developer",
                    builder="Developer",
                    checker="QA",
                    build_id=build,
                )
            )
        db.add(
            TaskLanding(
                id="land-sib-a",
                project_id=PROJECT,
                task_id=TASK_A,
                state=landing_state,
                targets=[{"commit_sha": a_sha, "branch": worktrees.task_branch_name(TASK_A)}],
                order_key=1.0,
                landed_sha=a_sha if landing_state == "landed" else None,
            )
        )
        db.add(
            Run(
                id="run-sib-hand-in",
                project_id=PROJECT,
                agent="Developer",
                task_id=TASK_B,
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token("aw_run_sib-hand-in"),
            )
        )
        await db.commit()
    return {"Authorization": "Bearer aw_run_sib-hand-in"}


async def _complete_b(app, builder):
    return await app.patch(
        AGENT_TASKS.format(TASK_B), json={"status": "completed"}, headers=builder
    )


async def _assert_refused(answer, no_check_run, *, target):
    assert answer.status_code == 409, answer.text
    detail = answer.json()["detail"]
    assert detail["code"] == "merge_conflict"
    [conflict] = detail["conflicts"]
    assert conflict["paths"] == ["x.py"]
    assert conflict["with_task"] == "SIB-A"
    assert conflict["target"] == target
    assert conflict["merge_command"].startswith("git merge --no-ff ")
    for said in ("x.py", "SIB-A", "git merge --no-ff"):
        assert said in detail["message"]
    async with async_session_factory() as db:
        task = await db.get(Task, TASK_B)
        assert task.status == "in_progress", "a refused hand-in leaves the task where it was"
        moves = list(
            (await db.execute(select(TaskTransition).where(TaskTransition.task_id == TASK_B)))
            .scalars()
            .all()
        )
    assert [m for m in moves if m.to_status in ("revision_needed", "completed")] == []
    assert no_check_run == [], "no check run, so no review, starts"
    [row] = [r for r in await _rows(TASK_B) if r.kind == "hand_in_refused"]
    assert (row.other_task_id, row.paths, row.target, row.run_id) == (
        TASK_A,
        ["x.py"],
        target,
        "run-sib-hand-in",
    )


def _conflicting(root):
    return _hand_in_repo(
        root, {"x.py": X_BASE.replace("0", "A")}, {"x.py": X_BASE.replace("0", "B")}
    )


async def test_hand_in_refused_when_landed_work_conflicts(
    app, auth_headers, bind_runner, tmp_path, no_check_run
):
    a_sha = _conflicting(tmp_path)
    _land(tmp_path, "main", a_sha)
    builder = await _hand_in_tasks(app, auth_headers, bind_runner, a_sha, landing_state="landed")
    await _assert_refused(await _complete_b(app, builder), no_check_run, target="main")


async def test_queued_and_pr_branch_queued_approved_work_refuses(
    app, auth_headers, bind_runner, tmp_path, no_check_run
):
    """A's work approved and queued, not yet on main: B's conflicting hand-in is refused naming
    A, and nothing moves main."""
    a_sha = _conflicting(tmp_path)
    main_before = _git(tmp_path, "rev-parse", "main")
    builder = await _hand_in_tasks(app, auth_headers, bind_runner, a_sha, landing_state="queued")
    await _assert_refused(await _complete_b(app, builder), no_check_run, target="approved SIB-A")
    assert _git(tmp_path, "rev-parse", "main") == main_before


async def test_queued_and_pr_branch_build_branch_refuses(
    app, auth_headers, bind_runner, tmp_path, no_check_run
):
    """With pull-request landing, A's work on the build's branch (not on main) refuses B."""
    build = "build-sibpr00000a"
    a_sha = _conflicting(tmp_path)
    pr_branch = pull_requests.build_branch_name(build)
    _git(tmp_path, "branch", pr_branch, "main")
    _land(tmp_path, pr_branch, a_sha)
    builder = await _hand_in_tasks(
        app, auth_headers, bind_runner, a_sha, landing_state="landed", build=build
    )
    await _assert_refused(await _complete_b(app, builder), no_check_run, target=pr_branch)


async def test_clean_overlap_hand_in_passes_and_names_the_overlap(
    app, auth_headers, bind_runner, tmp_path, no_check_run
):
    """A changed one() in y.py and landed; B changed two() in y.py: accepted, the overlap named."""
    a_sha = _hand_in_repo(
        tmp_path,
        {"y.py": Y_BASE.replace("return 1", "return 'A'")},
        {"y.py": Y_BASE.replace("return 2", "return 'B'")},
    )
    _land(tmp_path, "main", a_sha)
    builder = await _hand_in_tasks(app, auth_headers, bind_runner, a_sha, landing_state="landed")
    done = await _complete_b(app, builder)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "completed"
    assert done.json()["sibling_overlaps"] == [{"task": "SIB-A", "paths": ["y.py"]}]
    assert no_check_run == [TASK_B], "the completion went on to its checks"
    assert [r for r in await _rows(TASK_B) if r.kind == "hand_in_refused"] == []


async def test_clean_overlap_hand_in_names_landed_work_brought_in(
    app, auth_headers, bind_runner, tmp_path, no_check_run
):
    """A landed and the Hub merged it into B's branch (FR-7): B's branch holds A, so git shows no
    difference, but A changed y.py as B did and it merged cleanly -- still an overlap (the
    siblings drive's C, PTSWT-7)."""
    a_sha = _hand_in_repo(
        tmp_path,
        {"y.py": Y_BASE.replace("return 1", "return 'A'")},
        {"y.py": Y_BASE.replace("return 2", "return 'B'")},
    )
    _land(tmp_path, "main", a_sha)
    _land(tmp_path, worktrees.task_branch_name(TASK_B), _git(tmp_path, "rev-parse", "main"))
    builder = await _hand_in_tasks(app, auth_headers, bind_runner, a_sha, landing_state="landed")
    async with async_session_factory() as db:
        db.add(
            sibling_awareness.new_row(
                project_id=PROJECT,
                kind="brought_in",
                task_id=TASK_B,
                other_task_id=TASK_A,
                paths=["y.py"],
                target="main",
                commit_sha=_git(tmp_path, "rev-parse", worktrees.task_branch_name(TASK_B)),
                detail="brought in",
            )
        )
        await db.commit()
    done = await _complete_b(app, builder)
    assert done.status_code == 200, done.text
    assert done.json()["sibling_overlaps"] == [{"task": "SIB-A", "paths": ["y.py"]}]


async def test_clean_overlap_hand_in_absent_when_nothing_is_shared(
    app, auth_headers, bind_runner, tmp_path, no_check_run
):
    a_sha = _hand_in_repo(tmp_path, {"y.py": Y_BASE + "\n# A\n"}, {"x.py": X_BASE + "# B\n"})
    _land(tmp_path, "main", a_sha)
    builder = await _hand_in_tasks(app, auth_headers, bind_runner, a_sha, landing_state="landed")
    done = await _complete_b(app, builder)
    assert done.status_code == 200, done.text
    assert done.json()["sibling_overlaps"] == []


async def test_hand_in_blames_the_task_whose_own_work_conflicts(tmp_path):
    """C changed x.py and landed; A, touching only a.py, brought main (holding C) in and landed
    after it. B's conflict on x.py is C's, not A's, whether each landing is recorded by the task's
    tip or by a batch prefix that holds the whole of main."""
    root = tmp_path
    _git(root, "init", "-q", "-b", "main")
    (root / "x.py").write_text(X_BASE)
    (root / "a.py").write_text("a = 0\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    _branch(root, "task-B", {"x.py": X_BASE.replace("0", "B")})
    _branch(root, "task-C", {"x.py": X_BASE.replace("0", "C")})
    c_tip = _git(root, "rev-parse", "task-C")
    _land(root, "main", c_tip)
    _branch(root, "task-A", {"a.py": "a = 1\n"})
    _git(root, "checkout", "-q", "task-A")
    _git(root, "merge", "-q", "--no-ff", "-m", "Bring in landed work", "main")
    _git(root, "checkout", "-q", "main")
    a_tip = _git(root, "rev-parse", "task-A")
    _land(root, "main", a_tip)
    prefix = _git(root, "rev-parse", "main")

    for reached_a, reached_c in (([a_tip], [c_tip]), ([prefix], [prefix])):
        conflicts, overlaps = sibling_awareness._hand_in_comparison(
            root,
            "task-B",
            "main",
            [],
            [("task-A", reached_a, [a_tip]), ("task-C", reached_c, [c_tip])],
        )
        assert [(c["with_task"], c["paths"]) for c in conflicts] == [("task-C", ["x.py"])]
        assert overlaps == []


# ---------------------------------------------------------------------------
# FR-7 and FR-8: landing_merges and landing_note
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402
import threading  # noqa: E402

from hub import landing_queue, run_task_binding  # noqa: E402
from hub.api.v1 import agent_trigger  # noqa: E402
from hub.db.models import LandingBatch  # noqa: E402

X_LAND = 'def fmt(value):\n    """Format a value."""\n    return str(value)\n'
Y_LAND = 'class Bar:\n    """A bar."""\n    size = 1\n\n\ndef g():\n    return 1\n'

#: The landing criterion's tasks: who they are, their status, and what their branch changes.
LANDING_TASKS = {
    # A renames fmt (and changes its body) in x.py and changes class Bar in y.py.
    "A": (
        "approved",
        {
            "x.py": X_LAND.replace("def fmt", "def render").replace("str(", "repr("),
            "y.py": Y_LAND.replace("size = 1", "size = 2"),
        },
    ),
    "B": ("in_progress", {"y.py": Y_LAND.replace("return 1", "return 'B'")}),
    "C": ("in_progress", {"x.py": X_LAND.replace("str(", "format(")}),
    "D": ("in_progress", {"z.py": "z = 'D'\n"}),
    "E": ("under_review", {"y.py": Y_LAND.replace("return 1", "return 'E'")}),
    "F": ("in_progress", {"y.py": Y_LAND.replace("return 1", "return 'F'")}),
}


def _lid(letter):
    return f"task-{letter.lower() * 12}"


def _tip(root, letter):
    return _git(root, "rev-parse", worktrees.task_branch_name(_lid(letter)))


async def _landing_setup(root, loop_id=None):
    """main with x.py, y.py and z.py; a branch per task; B and F checked out where the Hub puts a
    task's checkout, F with an uncommitted edit. Answers every branch tip."""
    _git(root, "init", "-q", "-b", "main")
    (root / "x.py").write_text(X_LAND)
    (root / "y.py").write_text(Y_LAND)
    (root / "z.py").write_text("z = 0\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    for letter, (_, files) in LANDING_TASKS.items():
        _branch(root, worktrees.task_branch_name(_lid(letter)), files)
    for letter in ("B", "F"):
        where = worktrees.task_worktree_path(root, _lid(letter))
        _git(root, "worktree", "add", "-q", str(where), worktrees.task_branch_name(_lid(letter)))
    (worktrees.task_worktree_path(root, _lid("F")) / "y.py").write_text("uncommitted\n")
    async with async_session_factory() as db:
        (await db.get(Project, PROJECT)).main_branch = "main"
        for letter, (status, _) in LANDING_TASKS.items():
            db.add(_running(letter, status, loop_id))
        await db.commit()
    return {letter: _tip(root, letter) for letter in LANDING_TASKS}


async def _land_a(root):
    """A lands on main through the landing queue's own record of a landed batch."""
    base = _git(root, "rev-parse", "main")
    _land(root, "main", _tip(root, "A"))
    landed = _git(root, "rev-parse", "main")
    async with async_session_factory() as db:
        db.add(
            LandingBatch(
                id="lbat-sib-a",
                project_id=PROJECT,
                base_sha=base,
                state="landing",
                task_ids=[_lid("A")],
                prefixes=[landed],
                merged_sha=landed,
            )
        )
        db.add(
            TaskLanding(
                id="land-sib-land-a",
                project_id=PROJECT,
                task_id=_lid("A"),
                state="landing",
                targets=[{"commit_sha": _tip(root, "A"), "branch": "x"}],
                order_key=1.0,
                batch_id="lbat-sib-a",
            )
        )
        await db.commit()
        landing = await db.get(TaskLanding, "land-sib-land-a")
    await landing_queue._record_landed(root, "main", "lbat-sib-a", base, [landed], [landing])
    await sibling_awareness.wait_for_pending()
    return landed


def _parents(root, letter):
    return _git(root, "log", "-1", "--format=%P", worktrees.task_branch_name(_lid(letter))).split()


def _message(root, letter):
    return _git(root, "log", "-1", "--format=%B", worktrees.task_branch_name(_lid(letter)))


async def test_landing_merges_clean_running_branches_only(app, tmp_path):
    tips = await _landing_setup(tmp_path)
    landed = await _land_a(tmp_path)

    # B: clean, no run, clean checkout -> a merge commit of the landed work, naming A.
    assert _parents(tmp_path, "B") == [tips["B"], landed]
    message = _message(tmp_path, "B")
    assert message.startswith(f"Bring in landed work of SIB-A ({_lid('A')})")
    assert "run_task_binding.task_checkout_lock" in message, "names the exclusion it held"
    checkout = worktrees.task_worktree_path(tmp_path, _lid("B"))
    assert _git(checkout, "status", "--porcelain") == "", "the checkout itself moved with it"
    assert "size = 2" in (checkout / "y.py").read_text()

    # C conflicts, D shares no file, E is handed in, F is dirty: none of their tips moved.
    for letter in "CDEF":
        assert _tip(tmp_path, letter) == tips[letter], letter
    assert (worktrees.task_worktree_path(tmp_path, _lid("F")) / "y.py").read_text() == (
        "uncommitted\n"
    )

    kinds = {
        letter: [(r.kind, r.other_task_id, r.paths) for r in await _rows(_lid(letter))]
        for letter in "BCDEF"
    }
    assert kinds["B"] == [("brought_in", _lid("A"), ["y.py"])]
    assert kinds["C"] == [("conflict", _lid("A"), ["x.py"])]
    assert kinds["D"] == [] and kinds["E"] == []
    assert kinds["F"] == [("deferred", _lid("A"), ["y.py"])]
    [b_row] = await _rows(_lid("B"))
    assert b_row.commit_sha == _tip(tmp_path, "B")


async def test_a_landing_without_a_batch_brings_its_work_in_too(app, tmp_path):
    """A project with no landing checks lands one task at a time (`land_by_merge`), never as a
    batch: its landing brings the work into running branches all the same. The siblings drive
    found it doing nothing there (PTSWT-7)."""
    tips = await _landing_setup(tmp_path)
    async with async_session_factory() as db:
        db.add(
            TaskLanding(
                id="land-sib-merge-a",
                project_id=PROJECT,
                task_id=_lid("A"),
                state="queued",
                targets=[
                    {
                        "commit_sha": tips["A"],
                        "branch": worktrees.task_branch_name(_lid("A")),
                        "task_id": _lid("A"),
                    }
                ],
                order_key=1.0,
            )
        )
        await db.commit()

    results = await landing_queue.land_by_merge("land-sib-merge-a")
    await sibling_awareness.wait_for_pending()

    assert [r.outcome for r in results] == ["merged"], results
    landed = _git(tmp_path, "rev-parse", "main")
    assert _parents(tmp_path, "B") == [tips["B"], landed]
    assert _message(tmp_path, "B").startswith(f"Bring in landed work of SIB-A ({_lid('A')})")
    assert [(r.kind, r.other_task_id) for r in await _rows(_lid("B"))] == [
        ("brought_in", _lid("A"))
    ]
    assert [(r.kind, r.other_task_id, r.paths) for r in await _rows(_lid("C"))] == [
        ("conflict", _lid("A"), ["x.py"])
    ]
    assert _tip(tmp_path, "C") == tips["C"]


async def test_landing_merges_wait_for_a_run_holding_the_checkout(app, tmp_path):
    tips = await _landing_setup(tmp_path)
    async with async_session_factory() as db:
        db.add(
            Run(
                id="run-sib-land-b",
                project_id=PROJECT,
                agent=WORKER,
                status="running",
                task_id=_lid("B"),
                turn_depth=0,
                capability_token_hash=hash_run_token("aw_run_sib-land-b"),
            )
        )
        await db.commit()
    landed = await _land_a(tmp_path)
    assert _tip(tmp_path, "B") == tips["B"], "a run holds B's checkout: nothing merged yet"
    assert [r.kind for r in await _rows(_lid("B"))] == ["deferred"]

    # The run ends; its turn-end hook brings the landed work in.
    async with async_session_factory() as db:
        (await db.get(Run, "run-sib-land-b")).status = "completed"
        await db.commit()
    await sibling_awareness.compare_at_turn_end("run-sib-land-b")
    assert _parents(tmp_path, "B") == [tips["B"], landed]
    assert "SIB-A" in _message(tmp_path, "B")
    assert [r.kind for r in await _rows(_lid("B"))][:2] == ["deferred", "brought_in"]


async def test_landing_merges_hold_a_run_start_until_the_merge_ends(app, tmp_path, monkeypatch):
    """The merge holds the exclusion a run start takes: a start asked for mid-merge waits."""
    assert agent_trigger.task_checkout_lock is run_task_binding.task_checkout_lock
    tips = await _landing_setup(tmp_path)
    merging, release = threading.Event(), threading.Event()
    real = sibling_awareness._merge_landed

    def slow_merge(*args):
        merging.set()
        release.wait(30)
        return real(*args)

    monkeypatch.setattr(sibling_awareness, "_merge_landed", slow_merge)
    landing = asyncio.create_task(_land_a(tmp_path))
    assert await asyncio.to_thread(merging.wait, 30), "the landing never started B's merge"
    lock = run_task_binding.task_checkout_lock(PROJECT, _lid("B"))
    started = asyncio.create_task(lock.acquire())
    await asyncio.sleep(0.2)
    assert not started.done(), "a run start waits while the merge is in progress"
    release.set()
    await asyncio.wait_for(started, 30)
    assert _parents(tmp_path, "B")[0] == tips["B"], "the start went ahead once the merge ended"
    lock.release()
    await landing


async def test_landing_note_delivered_once_to_the_tasks_that_share_files(app, tmp_path):
    async with async_session_factory() as db:
        loop = await _flow(db, "land")
    await _landing_setup(tmp_path, loop.id)
    landed = await _land_a(tmp_path)

    texts = {}
    for letter in "BCD":
        _, _, texts[letter] = await _flow_briefing(loop.id, _lid(letter))

    def note(text):
        start = text.index("SIB-A landed")
        lines = text[start:].splitlines()
        end = next(n for n, line in enumerate(lines) if line.startswith("-- "))
        return lines[: end + 1]

    b = note(texts["B"])
    assert len(b) <= sibling_awareness.MAX_NOTE_LINES
    said = "\n".join(b)
    assert f"SIB-A landed {landed[:12]}" in said
    assert "y.py (class Bar)" in said
    assert "x.py" not in said, "B shares only y.py with A"
    assert "merged into your branch" in said and "record your evidence again" in said

    c = note(texts["C"])
    assert len(c) <= sibling_awareness.MAX_NOTE_LINES
    said = "\n".join(c)
    assert "x.py (" in said and "fmt" in said
    assert "conflicts with your branch in x.py" in said
    assert "SIB-A landed" not in texts["D"]

    # B's following turn does not repeat it; each delivery is a row naming the landed commit.
    _, _, again = await _flow_briefing(loop.id, _lid("B"))
    assert "SIB-A landed" not in again
    [delivered] = [r for r in await _rows(_lid("B")) if r.kind == "note_delivered"]
    assert (delivered.other_task_id, delivered.commit_sha) == (_lid("A"), landed)


async def test_landing_note_is_capped_at_twenty_lines(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    paths = [f"f{n:02}.py" for n in range(30)]
    for path in paths:
        (tmp_path / path).write_text("a = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    for path in paths:
        (tmp_path / path).write_text("a = 2\n")
    _git(tmp_path, "commit", "-q", "-am", "all")
    text = sibling_awareness._note(
        tmp_path, "SIB-A", base, _git(tmp_path, "rev-parse", "HEAD"), paths, conflict=["f00.py"]
    )
    lines = text.splitlines()
    assert len(lines) == sibling_awareness.MAX_NOTE_LINES
    assert lines[-2].startswith("  ... and ") and lines[-1].startswith("-- conflicts")


# ---------------------------------------------------------------------------
# FR-9: collisions_recorded -- queryable, and shown by the divergence route
# ---------------------------------------------------------------------------


async def test_collisions_recorded(app, auth_headers):
    from datetime import datetime, timedelta, timezone

    shown = ("overlap", "conflict", "hand_in_refused", "brought_in", "deferred", "note_delivered")
    async with async_session_factory() as db:
        for n, kind in enumerate(shown):
            db.add(
                sibling_awareness.new_row(
                    project_id=PROJECT,
                    kind=kind,
                    task_id=f"task-{n}",
                    other_task_id="task-other",
                    paths=[f"f{n}.py"],
                )
            )
        db.add(sibling_awareness.new_row(project_id=PROJECT, kind="predicted_overlap", task_id="t"))
        old = sibling_awareness.new_row(project_id=PROJECT, kind="conflict", task_id="task-old")
        old.created_at = datetime.now(timezone.utc) - timedelta(days=8)
        db.add(old)
        await db.commit()

    result = await dashboard_query.run_query(
        PROJECT,
        "select kind, task_id, other_task_id, paths, created_at from task_collisions "
        "where kind != 'predicted_overlap' and task_id != 'task-old'",
    )
    assert sorted(row[0] for row in result["rows"]) == sorted(shown)

    answer = await app.get(f"/api/v1/projects/{PROJECT}/worktrees/conflicts", headers=auth_headers)
    assert answer.status_code == 200, answer.text
    actions = answer.json()["hub_actions"]
    assert sorted(a["kind"] for a in actions) == sorted(shown), "same events, 7 days, no prediction"
    assert [a["task_id"] for a in actions] == [f"task-{n}" for n in reversed(range(len(shown)))]
    assert actions[0]["paths"] == ["f5.py"] and actions[0]["other_task_id"] == "task-other"
    assert actions[0]["created_at"]
