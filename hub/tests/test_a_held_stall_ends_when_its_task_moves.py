"""PRBLE-9: a stall saying who holds a task, or that its review cannot be delivered, ends once the
task moves. In drive d1201 a task's 'Builder could not start ... still assigned to Builder' stall
stayed on the Overview after the task was approved, when nothing it said was true any more."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from hub import stalls
from hub.db.engine import async_session_factory
from hub.db.models import Stall, Task

from .conftest import TEST_PROJECT_ID
from .test_overview_route import _add, _read, _task
from .test_task_integration import approve, drive_to

P = TEST_PROJECT_ID
ABANDONED = (
    "Builder could not start: delivery failed 3 times. The Hub stopped retrying, and T-4 ('Four') "
    "is still assigned to Builder. Fix Builder's runner and message Builder, or reassign the task."
)


async def _report(task_id: str, cause: str, text: str) -> None:
    stalls.report(P, cause=cause, subject=task_id, text=text, task_id=task_id)
    await stalls.drain()


async def _outcomes() -> dict:
    async with async_session_factory() as db:
        rows = (await db.execute(select(Stall))).scalars().all()
    return {row.key: row.outcome for row in rows}


@pytest.mark.asyncio
async def test_an_abandoned_delivery_stall_leaves_the_overview_once_its_task_is_approved(
    app, auth_headers
):
    await _add(_task("task-4a", status="pending", assignee="Builder"))
    await _report("task-4a", "delivery_refused", ABANDONED)
    needs = (await _read(app, auth_headers))["needs"]
    assert [n["kind"] for n in needs if n["kind"] == "stall"] == ["stall"]

    response = await approve(app, auth_headers, "task-4a")
    assert response.status_code == 200, response.text
    await stalls.drain()

    # The approval in this test project lands nowhere, which is its own integration stall.
    assert (await _outcomes())["delivery_refused:task-4a"] == "resolved"
    assert not [n for n in (await _read(app, auth_headers))["needs"] if n["kind"] == "stall"]


@pytest.mark.asyncio
async def test_any_move_ends_the_tasks_held_stalls_and_no_other(app, auth_headers):
    await _add(_task("task-4b", status="assigned", assignee="Builder"))
    await _report("task-4b", "delivery_refused", ABANDONED)
    await _report("task-4b", "review_unstaffed", "QA is named on task-4b and is not reviewing it.")
    await _report("task-4b", "integration_skipped", "The checkout has uncommitted changes.")

    response = await drive_to(app, auth_headers, "task-4b", "in_progress")
    assert response.status_code == 200, response.text
    await stalls.drain()

    assert await _outcomes() == {
        "delivery_refused:task-4b": "resolved",
        "review_unstaffed:task-4b": "resolved",
        "integration_skipped:task-4b": "open",
    }
    async with async_session_factory() as db:
        row = (
            await db.execute(select(Stall).where(Stall.key == "delivery_refused:task-4b"))
        ).scalar_one()
    assert row.outcome_detail == "The task moved to in_progress."


@pytest.mark.asyncio
async def test_a_stall_seen_again_after_the_move_stays_open(app):
    """A firing that found the trouble still there after the move raised it again: it holds."""
    await _add(_task("task-4c", status="assigned", assignee="Builder"))
    await _report("task-4c", "delivery_refused", ABANDONED)
    async with async_session_factory() as db:
        ended = await stalls.end_held_stalls(
            db,
            P,
            "task-4c",
            "The task moved to assigned.",
            seen_before=datetime.now(timezone.utc) - timedelta(minutes=1),
        )
    assert ended == 0
    assert await _outcomes() == {"delivery_refused:task-4c": "open"}


@pytest.mark.asyncio
async def test_the_sweep_ends_held_stalls_of_tasks_finished_or_gone(app):
    """The backstop for a move no transition made: a task deleted, or written approved directly."""
    await _add(
        _task("task-4d", status="pending", assignee="Builder"),
        _task("task-4e", status="pending", assignee="Builder"),
        _task("task-4f", status="pending", assignee="Builder"),
    )
    for task_id in ("task-4d", "task-4e", "task-4f"):
        await _report(task_id, "delivery_refused", ABANDONED)
    async with async_session_factory() as db:
        (await db.get(Task, "task-4d")).status = "approved"
        await db.delete(await db.get(Task, "task-4e"))
        await db.commit()
    async with async_session_factory() as db:
        await stalls._sweep(db, datetime.now(timezone.utc))
    await stalls.drain()

    assert await _outcomes() == {
        "delivery_refused:task-4d": "resolved",
        "delivery_refused:task-4e": "resolved",
        "delivery_refused:task-4f": "open",
    }
