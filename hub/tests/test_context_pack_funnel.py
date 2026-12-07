"""Pushed lessons are counted as read and named, and the funnel is a data-note query
(`each-task-s-briefing-carries-the-few-items-that-matter`, FR-9, FR-10, D3).

Read is a `vault_reads` row for the lesson in the run that received the briefing; named is a
`context_push_uses` row the Hub writes when that run writes the lesson's id in its task notes, an
evidence summary, its checkpoint notes or a verdict. Every write here goes through the agent route
with the writing run's own credential, and the worked query quoted in the data note
(`data_notes.PUSHED_LESSONS_QUERY`) is run as quoted through the agent's dashboard query route,
its rows read in the order the route returns them.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional, Tuple

import pytest
from sqlalchemy import select, update

from hub import context_pack, data_notes, send_back_restart, turn_scheduler
from hub.agent_auth import hash_run_token
from hub.db.engine import async_session_factory
from hub.db.models import (
    Agent,
    ContextPush,
    ContextPushUse,
    Conversation,
    InboundQueueEntry,
    Run,
    Task,
    TaskTransition,
    VaultRead,
)

from .test_spec_documents_api import PATH, _create, _document, _submit, run_headers  # noqa: F401
from .test_vault_readers import _source

pytestmark = pytest.mark.asyncio

PROJECT = "proj-test"
AGENT_ACTIONS = "/api/v1/agent-actions"
QUERY = f"{AGENT_ACTIONS}/dashboards/query"
TASK = "task-cpfunnel0001"
BUILDER, REVIEWER = "dev", "qa"
#: Inside the quoted query's period, and before it.
IN_PERIOD = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
BEFORE_PERIOD = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


async def _run(
    run_id: str, agent: str, *, task_id: Optional[str] = None, conversation: bool = False
) -> dict:
    """A live run of *agent*, and the credential only it holds."""
    secret = f"aw_run_{run_id}-secret"
    async with async_session_factory() as db:
        if await db.get(Agent, f"ag-{agent}") is None:
            db.add(Agent(id=f"ag-{agent}", project_id=PROJECT, name=agent))
        conversation_id = None
        if conversation:
            conversation_id = f"conv-{run_id}"
            db.add(
                Conversation(id=conversation_id, project_id=PROJECT, agent=agent, lifecycle="open")
            )
        db.add(
            Run(
                id=run_id,
                project_id=PROJECT,
                agent=agent,
                status="running",
                turn_depth=0,
                task_id=task_id,
                conversation_id=conversation_id,
                capability_token_hash=hash_run_token(secret),
            )
        )
        await db.commit()
    return {"Authorization": f"Bearer {secret}"}


async def _push(
    entry_id: str,
    run_id: Optional[str],
    agent: str,
    role: str,
    lessons: List[str],
    *,
    task_id: str = TASK,
    at: datetime = IN_PERIOD,
) -> None:
    """A briefing composed into queue entry *entry_id* for *agent*, delivered to *run_id* (None:
    not delivered yet), carrying *lessons*, logged by the push log's own writer."""
    async with async_session_factory() as db:
        db.add(
            InboundQueueEntry(
                id=entry_id,
                project_id=PROJECT,
                agent=agent,
                origin_type="job",
                content="briefing",
                hop_depth=0,
                state="delivered" if run_id else "queued",
                delivered_in_run_id=run_id,
                task_id=task_id,
            )
        )
        pack = context_pack.Pack(
            lessons=[
                context_pack.PackItem(
                    lesson_id=lesson,
                    rank=rank,
                    state="promoted",
                    matched=[context_pack.PATH],
                    matched_value="hub/hub/x.py",
                )
                for rank, lesson in enumerate(lessons, start=1)
            ]
        )
        await context_pack.record(db, PROJECT, entry_id, task_id, role, pack)
        await db.execute(
            update(ContextPush).where(ContextPush.entry_id == entry_id).values(created_at=at)
        )
        await db.commit()


async def _uses() -> List[Tuple[str, str, str]]:
    """Every named row, as (run, where, lesson)."""
    async with async_session_factory() as db:
        rows = await db.execute(
            select(ContextPushUse.run_id, ContextPushUse.where, ContextPush.lesson_id)
            .join(ContextPush, ContextPush.id == ContextPushUse.push_id)
            .order_by(ContextPushUse.sequence)
        )
        return [tuple(row) for row in rows.all()]


async def _funnel(app, headers) -> dict:
    got = await app.post(QUERY, json={"sql": data_notes.PUSHED_LESSONS_QUERY}, headers=headers)
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["columns"] == ["Lesson", "Role", "Pushed", "Read", "Named"]
    return body


async def test_read_counted_in_same_run_only(app, auth_headers) -> None:
    lesson = (await _source(app, auth_headers, "Lesson one"))["id"]
    other = (await _source(app, auth_headers, "Lesson two"))["id"]
    r1 = await _run("run-cpf-r1", BUILDER)
    r2 = await _run("run-cpf-r2", "dev2")
    await _push("ent-cpf-r1", "run-cpf-r1", BUILDER, "build", [lesson])
    await _push("ent-cpf-r2", "run-cpf-r2", "dev2", "build", [other], task_id="task-cpfunnel0002")

    for headers in (r1, r2):
        read = await app.get(f"{AGENT_ACTIONS}/vault/entries/{lesson}", headers=headers)
        assert read.status_code == 200, read.text
    async with async_session_factory() as db:
        reads = sorted(
            (r.run_id, r.entry_id) for r in (await db.execute(select(VaultRead))).scalars()
        )
    assert reads == sorted([("run-cpf-r1", lesson), ("run-cpf-r2", lesson)])

    rows = (await _funnel(app, r1))["rows"]
    by_lesson = {(row[0], row[1]): row[2:] for row in rows}
    # L1 reached one run and was read in it; R2's read of L1, never pushed to R2, is not a read.
    assert by_lesson[(lesson, "build")] == [1, 1, 0]
    assert by_lesson[(other, "build")] == [1, 0, 0]


async def _hold(
    task_id: str, assignee: str, status: str, moves: List[Tuple[str, str, str]]
) -> None:
    async with async_session_factory() as db:
        task = await db.get(Task, task_id)
        task.assignee, task.status = assignee, status
        start = len(
            (await db.execute(select(TaskTransition).where(TaskTransition.task_id == task_id)))
            .scalars()
            .all()
        )
        for index, (before, after, agent) in enumerate(moves, start=start):
            db.add(
                TaskTransition(
                    id=f"ttr-cpf{index:03d}",
                    project_id=PROJECT,
                    task_id=task_id,
                    from_status=before,
                    to_status=after,
                    actor_kind="run",
                    actor_agent=agent,
                    origin="actor",
                )
            )
        await db.commit()


@pytest.fixture
def scheduled(monkeypatch):
    async def record(project_id, agent):
        return None

    monkeypatch.setattr(turn_scheduler, "schedule_accepted", record)


async def test_named_in_notes_evidence_checkpoint_verdict(
    app, auth_headers, run_headers, scheduled  # noqa: F811
) -> None:
    lesson, stranger = "src-cpf00000001a", "src-cpf00000002b"
    await _create(app, auth_headers)
    saved = await _submit(app, run_headers, _document(), path=PATH)
    assert saved.status_code == 200, saved.text
    async with async_session_factory() as db:
        db.add(
            Task(
                id=TASK,
                project_id=PROJECT,
                title="Build it",
                description="Build the thing.",
                status="in_progress",
                assignee=BUILDER,
            )
        )
        await db.commit()
    builder = await _run("run-cpf-b1", BUILDER, task_id=TASK, conversation=True)
    reviewer = await _run("run-cpf-v1", REVIEWER, task_id=TASK)
    bystander = await _run("run-cpf-x1", "other", task_id=TASK, conversation=True)
    await _push("ent-cpf-b1", "run-cpf-b1", BUILDER, "build", [lesson])
    await _push("ent-cpf-v1", "run-cpf-v1", REVIEWER, "review", [lesson])

    # The builder names the lesson, and an id it was never pushed, in all three places.
    both = f"Followed {lesson}; {stranger} did not apply."
    noted = await app.patch(f"{AGENT_ACTIONS}/tasks/{TASK}", json={"notes": both}, headers=builder)
    assert noted.status_code == 200, noted.text
    recorded = await app.post(
        f"{AGENT_ACTIONS}/spec/evidence",
        json={"identifier": "FR-1", "summary": both, "task_id": TASK},
        headers=builder,
    )
    assert recorded.status_code == 201, recorded.text
    checkpoint = await app.post(
        f"{AGENT_ACTIONS}/checkpoint-notes",
        json={"intent": "Finish the build.", "warnings": [both]},
        headers=builder,
    )
    assert checkpoint.status_code == 201, checkpoint.text
    # Saying it again in the same place adds nothing.
    again = await app.patch(f"{AGENT_ACTIONS}/tasks/{TASK}", json={"notes": both}, headers=builder)
    assert again.status_code == 200, again.text
    # A run the lesson was never pushed to writes its id: no row.
    stray = await app.post(
        f"{AGENT_ACTIONS}/checkpoint-notes", json={"intent": both}, headers=bystander
    )
    assert stray.status_code == 201, stray.text

    await _hold(
        TASK,
        REVIEWER,
        "under_review",
        [("in_progress", "completed", BUILDER), ("completed", "under_review", REVIEWER)],
    )
    sent_back = await app.patch(
        f"{AGENT_ACTIONS}/tasks/{TASK}",
        json={
            "status": "revision_needed",
            "notes": f"{lesson} was not followed: the retry is unbounded.",
            "reason_class": "defect",
            "fault_side": "work",
        },
        headers=reviewer,
    )
    assert sent_back.status_code == 200, sent_back.text
    await send_back_restart.settled()

    assert await _uses() == [
        ("run-cpf-b1", "task_notes", lesson),
        ("run-cpf-b1", "evidence", lesson),
        ("run-cpf-b1", "checkpoint_notes", lesson),
        ("run-cpf-v1", "verdict", lesson),
    ]


async def test_naming_never_fails_the_write(app, auth_headers, monkeypatch) -> None:
    """Counting is an aid: a failing lookup leaves the agent's notes recorded and no row."""
    headers = await _run("run-cpf-f1", BUILDER, conversation=True)
    await _push("ent-cpf-f1", "run-cpf-f1", BUILDER, "build", ["src-cpf00000003c"])

    async def broken(*_args, **_kwargs):
        raise RuntimeError("database is busy")

    monkeypatch.setattr(context_pack, "_pushed_to_run", broken)
    got = await app.post(
        f"{AGENT_ACTIONS}/checkpoint-notes",
        json={"intent": "Used src-cpf00000003c."},
        headers=headers,
    )
    assert got.status_code == 201, got.text
    assert await _uses() == []


async def test_data_note_query_counts_the_funnel(app, auth_headers) -> None:
    l1, l2 = "src-cpf0000000a1", "src-cpf0000000b2"
    headers = await _run("run-cpf-b1", BUILDER)
    for run_id, agent in (
        ("run-cpf-b2", BUILDER),
        ("run-cpf-v1", REVIEWER),
        ("run-cpf-b0", BUILDER),
    ):
        await _run(run_id, agent)
    # L1 reaches two builder runs and a reviewer's; L2 one builder run. Before the period, L1
    # reached another builder run; an entry not yet delivered reached no run at all.
    await _push("ent-cpf-b1", "run-cpf-b1", BUILDER, "build", [l1, l2])
    await _push("ent-cpf-b2", "run-cpf-b2", BUILDER, "build", [l1])
    await _push("ent-cpf-v1", "run-cpf-v1", REVIEWER, "review", [l1])
    await _push("ent-cpf-b0", "run-cpf-b0", BUILDER, "build", [l1], at=BEFORE_PERIOD)
    await _push("ent-cpf-q1", None, BUILDER, "build", [l2])
    async with async_session_factory() as db:
        # B1 reads and names L1; the reviewer names it in its verdict, twice over; B0 read and
        # named it too, outside the period.
        for run_id in ("run-cpf-b1", "run-cpf-b0"):
            db.add(
                VaultRead(
                    id=f"vr-{run_id}", project_id=PROJECT, entry_id=l1, agent=BUILDER, run_id=run_id
                )
            )
            await context_pack.note_named(
                db, PROJECT, run_id, context_pack.TASK_NOTES, f"Used {l1}."
            )
        await context_pack.note_named(db, PROJECT, "run-cpf-b1", context_pack.EVIDENCE, l1)
        await context_pack.note_named(db, PROJECT, "run-cpf-v1", context_pack.VERDICT, l1)
        await db.commit()

    body = await _funnel(app, headers)
    # In the order the route returns them: most pushed first, then by lesson and role.
    assert body["rows"] == [
        [l1, "build", 2, 1, 1],
        [l1, "review", 1, 0, 1],
        [l2, "build", 1, 0, 0],
    ]


async def test_the_trap_says_what_named_means() -> None:
    trap = dict(data_notes.TRAPS)[data_notes.PUSHED_LESSONS_TRAP]
    assert data_notes.PUSHED_LESSONS_TRAP == "Pushed lessons: pushed, read and named"
    assert "lower bound" in trap and "context_push_uses" in trap
    # The trap names where its worked query is, and the note carries it whole, with the detail.
    assert data_notes.PUSHED_LESSONS_SECTION in trap and data_notes.NOTE_ID in trap
    section = dict(data_notes.QUERIES)[data_notes.PUSHED_LESSONS_SECTION]
    assert data_notes.PUSHED_LESSONS_QUERY in section and "lower bound" in section
    for where in ("task_notes", "evidence", "checkpoint_notes", "verdict"):
        assert f"`{where}`" in section or f"'{where}'" in section
    for heading in (data_notes.PUSHED_LESSONS_TRAP, data_notes.PUSHED_LESSONS_SECTION):
        assert f"### {heading}" in data_notes.NOTE_TEXT
    assert data_notes.PUSHED_LESSONS_QUERY in data_notes.NOTE_TEXT
    # The search funnel beside it is unchanged.
    assert data_notes.FUNNEL_QUERY.startswith("with shown as (")


async def test_a_note_seeded_before_gets_the_worked_query(tmp_path) -> None:
    """A note seeded without the trap and its query gets both appended, the rest untouched."""
    from hub import vault

    root, private = tmp_path / "project", tmp_path / "private"
    root.mkdir()
    old = data_notes.NOTE_TEXT.split(f"### {data_notes.PUSHED_LESSONS_TRAP}")[0]
    vault.seed_source(
        root, private, entry_id=data_notes.NOTE_ID, name=data_notes.NOTE_NAME,
        type="note", content=old, added_by="hub",
    )  # fmt: skip
    assert data_notes.seed(root, private) is not None
    text = vault.read_entry(root, private, data_notes.NOTE_ID, 0)["content"]
    assert text.startswith(old)
    assert data_notes.PUSHED_LESSONS_QUERY in text
    for heading in (data_notes.PUSHED_LESSONS_TRAP, data_notes.PUSHED_LESSONS_SECTION):
        assert text.count(f"### {heading}") == 1, heading
    assert data_notes.seed(root, private) is None, "seeded twice"
