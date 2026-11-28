"""Finished conversations archive themselves (`screens-stop-repeating-work-on-every-read`).

FR-11: a conversation the Hub created is archived once it is finished -- its task approved or
rejected, or, with no task, 7 days with no run started and no input -- and never one the operator
started, one with a running run, or one holding undelivered input. FR-15: input that comes back to
a conversation the Hub archived is delivered there, reopening it; one the operator archived stays
archived, as before.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from hub.conversation_archive import AUTO_ARCHIVED, archive_finished_conversations
from hub.conversations import (
    REOPENED_FOR_DELIVERY,
    archive,
    conversation_attention,
    get_conversation_by_id,
    operator_thread_ids,
)
from hub.db.engine import async_session_factory
from hub.db.models import Conversation, EventLog, InboundQueueEntry, Run, Task

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
PROJECT = "proj-test"


async def _conversation(cid, *, agent="worker", origin="job", created_at=None, task_id=None):
    async with async_session_factory() as db:
        db.add(
            Conversation(
                id=cid,
                project_id=PROJECT,
                agent=agent,
                lifecycle="open",
                origin=origin,
                title=cid,
                lineage_id=cid,
                task_id=task_id,
                created_at=created_at or NOW - timedelta(days=30),
            )
        )
        await db.commit()


async def _run(run_id, cid, *, agent="worker", task_id=None, started_at=None, status="completed"):
    async with async_session_factory() as db:
        db.add(
            Run(
                id=run_id,
                project_id=PROJECT,
                agent=agent,
                status=status,
                turn_depth=0,
                conversation_id=cid,
                task_id=task_id,
                started_at=started_at or NOW - timedelta(days=20),
            )
        )
        await db.commit()


async def _a_task(task_id, status, *, assignee="worker", loop_id=None):
    async with async_session_factory() as db:
        db.add(
            Task(
                id=task_id,
                project_id=PROJECT,
                title=task_id,
                status=status,
                assignee=assignee,
                loop_id=loop_id,
            )
        )
        await db.commit()


async def _sweep(now=NOW):
    async with async_session_factory() as db:
        return await archive_finished_conversations(db, now=now)


async def _state(cid):
    async with async_session_factory() as db:
        conversation = await get_conversation_by_id(db, cid)
        return conversation.lifecycle, conversation.archived_by


async def _events(event_type):
    async with async_session_factory() as db:
        rows = await db.execute(select(EventLog).where(EventLog.event_type == event_type))
        return [row.data for row in rows.scalars().all()]


# --- archiving --------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["approved", "rejected"])
async def test_task_closed_archives_its_conversation(app, status):
    """archive-on-task-closed. The task is found by the conversation's run, because approving a
    task releases `Conversation.task_id`."""
    await _a_task("task-closed", status)
    await _conversation("conv-closed", created_at=NOW - timedelta(hours=1))
    await _run("run-closed", "conv-closed", task_id="task-closed", started_at=NOW)

    assert await _sweep() == 1

    assert await _state("conv-closed") == ("archived", "hub")
    [event] = await _events(AUTO_ARCHIVED)
    assert event == {"conversation_ids": ["conv-closed"], "reasons": {"conv-closed": "task_closed"}}


async def test_task_closed_by_the_conversations_own_binding(app):
    await _a_task("task-bound", "approved")
    await _conversation("conv-bound", created_at=NOW, task_id="task-bound")
    assert await _sweep() == 1
    assert await _state("conv-bound") == ("archived", "hub")


async def test_task_closed_leaves_open_work_alone(app):
    await _a_task("task-open", "in_progress")
    await _conversation("conv-open-task")
    await _run("run-open-task", "conv-open-task", task_id="task-open")
    assert await _sweep() == 0
    assert await _state("conv-open-task") == ("open", None)


async def test_idle_seven_days_archives_and_six_does_not(app):
    """archive-on-idle: the latest of creation, last run start and last input decides."""
    await _conversation("conv-idle-old")
    await _run("run-idle-old", "conv-idle-old", started_at=NOW - timedelta(days=7, minutes=1))
    await _conversation("conv-idle-young")
    await _run("run-idle-young", "conv-idle-young", started_at=NOW - timedelta(days=6, hours=23))
    await _conversation("conv-idle-input")
    async with async_session_factory() as db:
        db.add(
            InboundQueueEntry(
                id="entry-idle-input",
                project_id=PROJECT,
                agent="worker",
                origin_type="operator",
                content="late",
                hop_depth=0,
                conversation_id="conv-idle-input",
                state="delivered",
                arrived_at=NOW - timedelta(days=1),
            )
        )
        await db.commit()

    assert await _sweep() == 1

    assert await _state("conv-idle-old") == ("archived", "hub")
    assert await _state("conv-idle-young") == ("open", None)
    assert await _state("conv-idle-input") == ("open", None)
    [event] = await _events(AUTO_ARCHIVED)
    assert event["reasons"] == {"conv-idle-old": "idle"}


async def test_never_archived_operator_running_or_undelivered(app):
    """archive-never-blocked."""
    await _a_task("task-never", "approved")
    await _conversation("conv-operator", origin="operator")
    await _conversation("conv-running")
    await _run("run-running", "conv-running", task_id="task-never", status="running")
    await _conversation("conv-undelivered")
    await _run("run-undelivered", "conv-undelivered", task_id="task-never")
    async with async_session_factory() as db:
        db.add(
            InboundQueueEntry(
                id="entry-undelivered",
                project_id=PROJECT,
                agent="worker",
                origin_type="operator",
                content="still waiting",
                hop_depth=0,
                conversation_id="conv-undelivered",
                state="queued",
                arrived_at=NOW - timedelta(days=20),
            )
        )
        await db.commit()

    assert await _sweep() == 0

    for cid in ("conv-operator", "conv-running", "conv-undelivered"):
        assert await _state(cid) == ("open", None), cid
    assert await _events(AUTO_ARCHIVED) == []


async def test_a_second_sweep_archives_nothing_more(app):
    await _conversation("conv-twice")
    assert await _sweep() == 1
    assert await _sweep() == 0
    assert len(await _events(AUTO_ARCHIVED)) == 1


async def test_the_operator_archives_as_the_operator_and_unarchive_clears_it(
    app, auth_headers, drain_conversation
):
    """The route records `operator`; a Hub-archived one unarchives from the same route (FR-12)."""
    await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={"data": {"agents": {"offline": {"runner": "manual"}}}},
        headers=auth_headers,
    )
    await _conversation("conv-by-hand", agent="offline")
    await _conversation("conv-by-hub", agent="offline", origin="peer")
    base = "/api/v1/projects/proj-test/agent/offline/conversations"
    archived = await app.post(f"{base}/conv-by-hand/archive", headers=auth_headers)
    assert archived.status_code == 200, archived.text
    assert await _state("conv-by-hand") == ("archived", "operator")

    assert await _sweep() == 1
    assert await _state("conv-by-hub") == ("archived", "hub")
    reopened = await app.post(f"{base}/conv-by-hub/unarchive", headers=auth_headers)
    assert reopened.status_code == 200, reopened.text
    assert await _state("conv-by-hub") == ("open", None)


async def test_the_unarchive_script_reopens_only_the_hubs(app):
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "scripts" / "unarchive_hub_archived.py"
    spec = importlib.util.spec_from_file_location("unarchive_hub_archived", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    await _conversation("conv-script-hub")
    await _conversation("conv-script-operator", origin="operator")
    assert await _sweep() == 1
    async with async_session_factory() as db:
        conversation = await get_conversation_by_id(db, "conv-script-operator")
        archive(conversation, by="operator")
        await db.commit()

    assert await module.unarchive_project(PROJECT, dry_run=True) == 1
    assert await _state("conv-script-hub") == ("archived", "hub")
    assert await module.unarchive_project(PROJECT, dry_run=False) == 1
    assert await _state("conv-script-hub") == ("open", None)
    assert await _state("conv-script-operator") == ("archived", "operator")


# --- reopening on delivery ---------------------------------------------------------------------


async def _sender_headers(run_id, agent, conversation_id):
    from hub.agent_auth import hash_run_token

    token = f"aw_run_{run_id}-secret"
    async with async_session_factory() as db:
        db.add(
            Run(
                id=run_id,
                project_id=PROJECT,
                agent=agent,
                status="running",
                turn_depth=0,
                conversation_id=conversation_id,
                capability_token_hash=hash_run_token(token),
            )
        )
        await db.commit()
    return {"Authorization": f"Bearer {token}"}


async def _roster(app, auth_headers):
    synced = await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={"data": {"agents": {"codex-1": {}, "haiku-1": {}, "offline": {"runner": "manual"}}}},
        headers=auth_headers,
    )
    assert synced.status_code == 200, synced.text


async def _peer_thread(app, auth_headers):
    """A sender's thread bound to a recipient thread that has taken its one message."""
    await _roster(app, auth_headers)
    await _conversation("conv-sender", agent="codex-1", origin="operator")
    headers = await _sender_headers("run-sender", "codex-1", "conv-sender")
    first = await _send(app, headers)
    thread = await _thread_of(first.json()["id"])
    async with async_session_factory() as db:
        for entry in (
            await db.execute(
                select(InboundQueueEntry).where(InboundQueueEntry.conversation_id == thread)
            )
        ).scalars():
            entry.state = "delivered"
        await db.commit()
    return headers, thread


async def _send(app, headers):
    response = await app.post(
        "/api/v1/agent-actions/messages",
        headers=headers,
        json={"recipient": "haiku-1", "content": "One more thing on this."},
    )
    assert response.status_code == 201, response.text
    return response


async def _thread_of(message_id):
    async with async_session_factory() as db:
        entry = (
            await db.execute(
                select(InboundQueueEntry).where(InboundQueueEntry.message_id == message_id)
            )
        ).scalar_one()
        return entry.conversation_id


async def _archive_as(cid, by):
    async with async_session_factory() as db:
        conversation = await get_conversation_by_id(db, cid)
        archive(conversation, by=by)
        await db.commit()


async def _triggered_conversation(app, auth_headers, drain_conversation):
    created = await app.post(
        "/api/v1/projects/proj-test/agent/trigger",
        json={"agent": "offline", "message": "Check the build"},
        headers=auth_headers,
    )
    assert created.status_code == 200, created.text
    cid = created.json()["conversation_id"]
    await drain_conversation(cid)
    return cid


async def _trigger_into(app, auth_headers, cid):
    return await app.post(
        "/api/v1/projects/proj-test/agent/trigger",
        json={"agent": "offline", "message": "Back to this", "conversation_id": cid},
        headers=auth_headers,
    )


async def test_reopen_peer_trigger_hub_archived(app, auth_headers, drain_conversation):
    """reopen-on-peer-and-trigger."""
    headers, thread = await _peer_thread(app, auth_headers)
    await _archive_as(thread, "hub")
    again = await _send(app, headers)
    assert await _thread_of(again.json()["id"]) == thread
    assert await _state(thread) == ("open", None)

    cid = await _triggered_conversation(app, auth_headers, drain_conversation)
    await _archive_as(cid, "hub")
    triggered = await _trigger_into(app, auth_headers, cid)
    assert triggered.status_code == 200, triggered.text
    assert triggered.json()["conversation_id"] == cid
    assert await _state(cid) == ("open", None)

    reopened = await _events(REOPENED_FOR_DELIVERY)
    assert {"conversation_id": thread, "by": "peer_message"} in reopened
    assert {"conversation_id": cid, "by": "trigger"} in reopened


async def test_operator_archived_stays_archived(app, auth_headers, drain_conversation):
    """operator-archived-stays (guard): a successor thread, and the trigger refused 409."""
    headers, thread = await _peer_thread(app, auth_headers)
    await _archive_as(thread, "operator")
    again = await _send(app, headers)
    assert await _thread_of(again.json()["id"]) != thread
    assert await _state(thread) == ("archived", "operator")

    cid = await _triggered_conversation(app, auth_headers, drain_conversation)
    archived = await app.post(
        f"/api/v1/projects/proj-test/agent/offline/conversations/{cid}/archive",
        headers=auth_headers,
    )
    assert archived.status_code == 200, archived.text
    triggered = await _trigger_into(app, auth_headers, cid)
    assert triggered.status_code == 409, triggered.text
    assert await _state(cid) == ("archived", "operator")
    assert await _events(REOPENED_FOR_DELIVERY) == []


async def test_reopen_sent_back_task_in_a_flow(app, auth_headers, bind_runner):
    """reopen-on-sent-back-task, the flow's firing: the builder's next turn is queued into the
    conversation it built the task in, which the Hub archived when the task was approved."""
    from .test_a_task_nothing_will_move_holds_nobody import _no_spawn
    from .test_flow_width import _flow
    from .test_review_turn import _roster

    owner, builder = "sb-owner", "sb-builder"
    await _roster(app, auth_headers, bind_runner, owner, builder)
    async with async_session_factory() as db:
        job, loop = await _flow(db, suffix="reopen", agent=owner)
    await _a_task("task-reopen", "approved", assignee=builder, loop_id=loop.id)
    await _conversation("conv-built", agent=builder, created_at=NOW)
    await _run("run-built", "conv-built", agent=builder, task_id="task-reopen", started_at=NOW)
    assert await _sweep() == 1
    assert await _state("conv-built") == ("archived", "hub")

    async with async_session_factory() as db:
        (await db.get(Task, "task-reopen")).status = "revision_needed"
        await db.commit()
    from hub.db.models import AIJob
    from hub.scheduler import JobScheduler

    with _no_spawn():
        async with async_session_factory() as db:
            fired = await JobScheduler()._fire_job_internal(
                await db.get(AIJob, job.id), trigger="scheduled", session=db
            )
    assert fired is True

    async with async_session_factory() as db:
        [entry] = (
            (
                await db.execute(
                    select(InboundQueueEntry).where(
                        InboundQueueEntry.agent == builder,
                        InboundQueueEntry.task_id == "task-reopen",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert entry.conversation_id == "conv-built"
    assert await _state("conv-built") == ("open", None)
    assert {"conversation_id": "conv-built", "by": "sent_back_task"} in await _events(
        REOPENED_FOR_DELIVERY
    )


async def test_reopen_sent_back_by_the_operators_rejection(app, auth_headers, tmp_path):
    """reopen-on-sent-back-task, end to end on the real routes: the operator rejects a piece of an
    approved task's evidence, the task goes back to its builder, and the builder's next turn is in
    the conversation the Hub archived."""
    from hub import assigned_task_start
    from hub.agent_auth import hash_run_token
    from hub.db.models import Agent

    from .test_approval_refuses_unaccepted_evidence import a_task_with_awaiting_evidence
    from .test_task_integration import BASE
    from .test_the_reviewers_verdict_decides_the_tasks_evidence import (
        AGENT_TASKS,
        ready,
        status_of,
        under_review,
    )

    async with async_session_factory() as db:
        db.add(Agent(id="ag-reopen-b", project_id=PROJECT, name="builder"))
        db.add(Agent(id="ag-reopen-r", project_id=PROJECT, name="reviewer"))
        for name in ("builder", "reviewer"):
            db.add(
                Run(
                    id=f"run-reopen-{name}",
                    project_id=PROJECT,
                    agent=name,
                    status="running",
                    turn_depth=0,
                    capability_token_hash=hash_run_token(f"aw_run_reopen{name}-secret"),
                )
            )
        await db.commit()
    builder = {"Authorization": "Bearer aw_run_reopenbuilder-secret"}
    reviewer = {"Authorization": "Bearer aw_run_reopenreviewer-secret"}

    await ready(app, auth_headers, builder, tmp_path)
    task, evidence, _work = await a_task_with_awaiting_evidence(
        app, auth_headers, builder, tmp_path
    )
    await under_review(app, auth_headers, task)
    approved = await app.patch(
        f"{AGENT_TASKS}/{task}", json={"status": "approved"}, headers=reviewer
    )
    assert approved.status_code == 200, approved.text
    async with async_session_factory() as db:
        for name in ("builder", "reviewer"):
            (await db.get(Run, f"run-reopen-{name}")).status = "completed"
        await db.commit()
    await _conversation("conv-builder-thread", agent="builder", created_at=NOW)
    await _run("run-builder-thread", "conv-builder-thread", agent="builder", task_id=task)
    assert await _sweep(now=datetime.now(timezone.utc)) >= 1
    assert await _state("conv-builder-thread") == ("archived", "hub")

    rejected = await app.post(
        f"{BASE}/spec/evidence/{evidence}/decision",
        json={"decision": "rejected", "reason": "this does not show the overdue list"},
        headers=auth_headers,
    )
    assert rejected.status_code == 200, rejected.text
    assert await status_of(task) == "revision_needed"

    await assigned_task_start.start_for_new_holder(task)

    async with async_session_factory() as db:
        entries = (
            (
                await db.execute(
                    select(InboundQueueEntry).where(
                        InboundQueueEntry.agent == "builder", InboundQueueEntry.task_id == task
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [entry.conversation_id for entry in entries] == ["conv-builder-thread"]
    assert await _state("conv-builder-thread") == ("open", None)
    assert {"conversation_id": "conv-builder-thread", "by": "sent_back_task"} in await _events(
        REOPENED_FOR_DELIVERY
    )


async def test_the_conversation_list_reads_plan_through_their_indexes(app):
    """FR-13: the reads every conversations list makes to find the operator's threads, and the
    question arm of its attention, are answered from migration 0196's indexes, not by walking the
    queue's rows or building every finished run into a temporary table (14 ms and 5 ms of the
    route on the operator's database, 2026-11-28)."""
    await _conversation("conv-plan")
    async with async_session_factory() as db:
        conn = (await db.connection()).sync_connection
        seen = []

        def capture(_conn, _cursor, statement, parameters, _context, _many):
            seen.append((statement, parameters))

        event.listen(conn, "before_cursor_execute", capture)
        try:
            await operator_thread_ids(db, PROJECT)
            await conversation_attention(db, ["conv-plan"])
        finally:
            event.remove(conn, "before_cursor_execute", capture)

        plans = {}
        for statement, parameters in seen:
            if statement.lstrip().upper().startswith("SELECT"):
                plan = await db.run_sync(
                    lambda sync, s=statement, p=parameters: sync.connection()
                    .exec_driver_sql("EXPLAIN QUERY PLAN " + s, p)
                    .all()
                )
                plans[statement] = " | ".join(row[-1] for row in plan)

    def plan_of(fragment):
        matches = [plan for statement, plan in plans.items() if fragment in statement]
        assert len(matches) == 1, (fragment, list(plans))
        return matches[0]

    assert "ix_inbound_queue_operator_threads" in plan_of("FROM inbound_queue_entries")
    assert "ix_checkpoints_project_cutovers" in plan_of("FROM checkpoints")
    assert "ix_conversations_project_started_from_checkpoint" in plan_of(
        "conversations.started_from_checkpoint_id IS NOT NULL"
    )
    questions = plan_of("FROM questions")
    assert "LIST SUBQUERY" not in questions and "SCAN runs" not in questions, questions
