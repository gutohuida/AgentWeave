"""A run this Hub lost is ended by the stall sweep, not left for a restart; and a mender reset
that changes nothing is refused.

The operator's Hub, 2026-11-29 (vault `src-0549b97d8132`): Architect's run on HSB-9 exited at
12:16 while the database was locked, so its end was never recorded. The row stayed `running` for
two hours and the task could not be started again; the stall sweep reported `dead_run` on every
pass, the mender reset the task to `assigned` 26 times while it already read `assigned`, and only
the 14:30 restart's `reconcile_interrupted_runs` ended the run.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from hub import instance_identity, run_liveness, stalls
from hub.db.engine import async_session_factory
from hub.db.models import Agent, Run, Task, TaskTransition
from hub.inbound_queue import deliver_entries_with_run, new_entry, queued_entries

from .test_a_stalled_project_wakes_the_mender import all_stalls, mender_run

HERE = "hub-here"
RESET = "/api/v1/agent-actions/mender/tasks/{}/reset"


@pytest.fixture
def this_hub(monkeypatch):
    monkeypatch.setattr(instance_identity, "_instance_id", HERE)


@pytest.fixture
def executing():
    added: list = []

    def add(run_id):
        run_liveness.active_app_server_runs.add(run_id)
        added.append(run_id)

    yield add
    for run_id in added:
        run_liveness.active_app_server_runs.discard(run_id)


async def _lost_run(run_id, *, started, instance_id=HERE, content="build HSB-9"):
    """A run recorded running on a task, carrying one delivered queue entry."""
    async with async_session_factory() as db:
        db.add(Agent(id=f"ag-{run_id}", project_id="proj-test", name=f"dev-{run_id}"[:32]))
        db.add(
            Task(
                id=f"task-{run_id}",
                project_id="proj-test",
                title="HSB-9",
                status="assigned",
                assignee=f"dev-{run_id}"[:32],
            )
        )
        entry = new_entry(
            project_id="proj-test",
            agent=f"dev-{run_id}"[:32],
            origin_type="operator",
            content=content,
            hop_depth=0,
        )
        db.add(entry)
        await db.commit()
        await deliver_entries_with_run(
            db,
            project_id="proj-test",
            agent=f"dev-{run_id}"[:32],
            entry_ids=[entry.id],
            run=Run(
                id=run_id,
                project_id="proj-test",
                agent=f"dev-{run_id}"[:32],
                status="running",
                turn_depth=0,
                task_id=f"task-{run_id}",
                started_at=started,
                instance_id=instance_id,
            ),
        )


async def _status(run_id):
    async with async_session_factory() as db:
        return (await db.get(Run, run_id)).status


@pytest.mark.asyncio
async def test_the_sweep_ends_a_run_this_hub_started_and_is_not_executing(app, this_hub):
    now = datetime.now(timezone.utc)
    await _lost_run("run-lost", started=now - timedelta(minutes=10))

    await stalls.sweep(now=now)

    async with async_session_factory() as db:
        run = await db.get(Run, "run-lost")
        assert (run.status, run.ended_at is not None) == ("interrupted", True)
        waiting = await queued_entries(db, "proj-test", "dev-run-lost")
        contents = [row.content for row in waiting]
    # Its input is back in the queue, and the task it held is free: the same sweep's assigned-task
    # backstop queues the turn that works it, with no restart and no mender.
    assert contents[0] == "build HSB-9"
    assert any(text.startswith("Work task task-run-lost") for text in contents[1:])
    # Ended rather than reported: there is nothing left for the mender to do.
    assert [row for row in await all_stalls() if row.cause == "dead_run"] == []


@pytest.mark.asyncio
async def test_a_run_this_hub_is_executing_is_left_running(app, this_hub, executing):
    now = datetime.now(timezone.utc)
    await _lost_run("run-live", started=now - timedelta(hours=1))
    executing("run-live")

    await stalls.sweep(now=now)

    assert await _status("run-live") == "running"


@pytest.mark.asyncio
async def test_a_run_still_inside_its_grace_is_left_running(app, this_hub):
    now = datetime.now(timezone.utc)
    await _lost_run("run-new", started=now - stalls.DEAD_RUN_GRACE + timedelta(minutes=1))

    await stalls.sweep(now=now)

    assert await _status("run-new") == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["another-hub", None])
async def test_a_run_this_hub_cannot_claim_is_reported_not_ended(app, this_hub, owner):
    """Another Hub's row, or one that cannot say whose it is, is not this process's to end."""
    now = datetime.now(timezone.utc)
    await _lost_run("run-other", started=now - timedelta(minutes=10), instance_id=owner)

    await stalls.sweep(now=now)

    assert await _status("run-other") == "running"
    if owner is None:
        assert [row.key for row in await all_stalls() if row.cause == "dead_run"] == [
            "dead_run:run-other"
        ]


@pytest.mark.asyncio
async def test_a_sweep_with_no_instance_id_ends_nothing(app):
    now = datetime.now(timezone.utc)
    await _lost_run("run-x", started=now - timedelta(minutes=10), instance_id=None)

    await stalls.sweep(now=now)

    assert await _status("run-x") == "running"


# --- the mender's reset ---------------------------------------------------------------------------


async def _task(status, assignee):
    async with async_session_factory() as db:
        db.add(Agent(id="ag-arch", project_id="proj-test", name="Architect"))
        db.add(Agent(id="ag-dev", project_id="proj-test", name="Developer"))
        db.add(
            Task(
                id="task-hsb9",
                project_id="proj-test",
                title="HSB-9",
                status=status,
                assignee=assignee,
            )
        )
        await db.commit()


async def _transitions():
    async with async_session_factory() as db:
        return (
            (
                await db.execute(
                    select(TaskTransition.id).where(TaskTransition.task_id == "task-hsb9")
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, assignee, body",
    [
        ("assigned", "Architect", {"status": "assigned", "assignee": "Architect"}),
        ("pending", None, {"status": "pending"}),
    ],
)
async def test_a_reset_that_changes_nothing_is_refused(app, status, assignee, body):
    await _task(status, assignee)
    mender = await mender_run()

    refused = await app.post(RESET.format("task-hsb9"), json=body, headers=mender)

    assert refused.status_code == 409, refused.text
    assert "changes nothing" in refused.json()["detail"]
    assert await _transitions() == []


@pytest.mark.asyncio
async def test_a_reset_to_another_profile_still_moves_the_holder(app):
    await _task("assigned", "Architect")
    mender = await mender_run()

    moved = await app.post(
        RESET.format("task-hsb9"),
        json={"status": "assigned", "assignee": "Developer"},
        headers=mender,
    )

    assert moved.status_code == 200, moved.text
    assert moved.json()["assignee"] == "Developer"
