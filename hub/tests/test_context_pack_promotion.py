"""Named lessons count toward promotion
(`each-task-s-briefing-carries-the-few-items-that-matter`, FR-12, D9).

When a task is approved, each lesson one of its build runs was pushed and named in its task notes,
evidence or checkpoint notes gains one `helped` entry `{build, task, run, at}`; a stood candidate
credited in two distinct builds is promoted. Pushes are logged by `context_pack.record` against a
queue entry delivered to the run, naming by `context_pack.note_named` as the agent routes call it,
and every approval goes through `apply_transition`, the one function every approval passes. The
lessons are real vault entries in the project's own vault, where the approval path looks for them.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from hub import context_pack, lessons, send_back_lessons, vault
from hub.db.engine import async_session_factory
from hub.db.models import Agent, InboundQueueEntry, Run, Task
from hub.task_transition_service import apply_transition
from hub.task_transitions import operator

from .conftest import TEST_PROJECT_ID

pytestmark = pytest.mark.asyncio

P = TEST_PROJECT_ID
BUILDER, REVIEWER = "dev", "qa"


async def _roots() -> Tuple[Path, Path]:
    async with async_session_factory() as db:
        return await context_pack._roots(db, P)


def _lesson(roots: Tuple[Path, Path], rule: str, *, verdict: Optional[str] = "stand") -> str:
    """A candidate lesson with no repeats and no failed check, its challenge *verdict* or none."""
    root, private = roots
    written = lessons.write_candidate(
        root,
        private,
        rule=rule,
        reason="It was sent back for it.",
        cites=["ttr-1"],
        origin={"kind": "send-back", "build": None, "task": None, "transition": "ttr-1"},
        paths=["hub/hub/x.py"],
        made_by={"job": "send-back-lessons"},
    )
    challenge = {"verdict": verdict, "reason": "r", "model": "m", "at": "x"} if verdict else None
    vault.update_lesson(
        root,
        private,
        written["id"],
        lambda b: {**b, "challenge": challenge, "last_validated": "2026-12-01"},
    )
    return written["id"]


def _block(roots: Tuple[Path, Path], lesson_id: str) -> Dict[str, Any]:
    return lessons.read(roots[0], roots[1], lesson_id)


async def _task(task_id: str, build: Optional[str]) -> None:
    async with async_session_factory() as db:
        for agent in (BUILDER, REVIEWER):
            if await db.get(Agent, f"ag-{agent}") is None:
                db.add(Agent(id=f"ag-{agent}", project_id=P, name=agent))
        db.add(
            Task(
                id=task_id,
                project_id=P,
                title=task_id,
                status="under_review",
                assignee=REVIEWER,
                build_id=build,
            )
        )
        await db.commit()


async def _named(task_id: str, run_id: str, role: str, where: str, lesson_ids: List[str]) -> None:
    """A briefing for *role* carrying *lesson_ids*, delivered to *run_id*, which then writes
    every id at *where*."""
    agent = BUILDER if role == context_pack.BUILD else REVIEWER
    entry_id = f"ent-{run_id}"
    async with async_session_factory() as db:
        db.add(Run(id=run_id, project_id=P, agent=agent, status="running", turn_depth=0))
        db.add(
            InboundQueueEntry(
                id=entry_id,
                project_id=P,
                agent=agent,
                origin_type="job",
                content="briefing",
                hop_depth=0,
                state="delivered",
                delivered_in_run_id=run_id,
                task_id=task_id,
            )
        )
        pack = context_pack.Pack(
            lessons=[
                context_pack.PackItem(
                    lesson_id=lesson,
                    rank=rank,
                    state="candidate",
                    matched=[context_pack.PATH],
                    matched_value="hub/hub/x.py",
                )
                for rank, lesson in enumerate(lesson_ids, start=1)
            ]
        )
        await context_pack.record(db, P, entry_id, task_id, role, pack)
        await db.flush()
        await context_pack.note_named(
            db, P, run_id, where, "Followed " + ", ".join(lesson_ids) + "."
        )
        await db.commit()


async def _approve(task_id: str) -> None:
    async with async_session_factory() as db:
        task = await db.get(Task, task_id)
        assert await apply_transition(db, task, "approved", operator()) is not None
        await db.commit()
    await send_back_lessons.settled()


async def test_two_builds_promote(app) -> None:
    roots = await _roots()
    l1 = _lesson(roots, "Guard the empty input.")
    await _task("task-cpp-a", "build-cpp-b1")
    await _task("task-cpp-c", "build-cpp-b2")
    await _named("task-cpp-a", "run-cpp-a", context_pack.BUILD, context_pack.TASK_NOTES, [l1])
    await _named("task-cpp-c", "run-cpp-c", context_pack.BUILD, context_pack.TASK_NOTES, [l1])

    await _approve("task-cpp-a")
    after_a = _block(roots, l1)
    assert after_a["state"] == lessons.CANDIDATE
    assert [(h["build"], h["task"], h["run"]) for h in after_a["helped"]] == [
        ("build-cpp-b1", "task-cpp-a", "run-cpp-a")
    ]

    await _approve("task-cpp-c")
    after_c = _block(roots, l1)
    assert after_c["state"] == lessons.PROMOTED
    assert after_c["last_validated"] == date.today().isoformat()
    assert lessons.helped_builds(after_c) == ["build-cpp-b1", "build-cpp-b2"]
    assert all(h["at"] for h in after_c["helped"])


async def test_naming_that_does_not_promote(app) -> None:
    roots = await _roots()
    l2 = _lesson(roots, "Name the lock you hold.")
    l3 = _lesson(roots, "Close the file you open.")
    l4 = _lesson(roots, "Bound the retry.")
    l5 = _lesson(roots, "Check the exit code.", verdict=None)
    for task_id, build in (
        ("task-cpp-l2a", "build-cpp-same"),
        ("task-cpp-l2b", "build-cpp-same"),
        ("task-cpp-l3a", "build-cpp-r1"),
        ("task-cpp-l3b", "build-cpp-r2"),
        ("task-cpp-l4a", "build-cpp-x1"),
        ("task-cpp-l4b", "build-cpp-x2"),
        ("task-cpp-l5a", "build-cpp-u1"),
        ("task-cpp-l5b", "build-cpp-u2"),
    ):
        await _task(task_id, build)
    build, review = context_pack.BUILD, context_pack.REVIEW
    # L2: two build runs of two tasks in one build, both approved.
    await _named("task-cpp-l2a", "run-cpp-l2a", build, context_pack.TASK_NOTES, [l2])
    await _named("task-cpp-l2b", "run-cpp-l2b", build, context_pack.EVIDENCE, [l2])
    # L3: only review runs' verdicts, across two builds.
    await _named("task-cpp-l3a", "run-cpp-l3a", review, context_pack.VERDICT, [l3])
    await _named("task-cpp-l3b", "run-cpp-l3b", review, context_pack.VERDICT, [l3])
    # L4: build runs in two builds, one task never approved.
    await _named("task-cpp-l4a", "run-cpp-l4a", build, context_pack.CHECKPOINT_NOTES, [l4])
    await _named("task-cpp-l4b", "run-cpp-l4b", build, context_pack.TASK_NOTES, [l4])
    # L5: unchallenged, named and approved in two builds.
    await _named("task-cpp-l5a", "run-cpp-l5a", build, context_pack.TASK_NOTES, [l5])
    await _named("task-cpp-l5b", "run-cpp-l5b", build, context_pack.TASK_NOTES, [l5])

    for task_id in (
        "task-cpp-l2a",
        "task-cpp-l2b",
        "task-cpp-l3a",
        "task-cpp-l3b",
        "task-cpp-l4a",
        "task-cpp-l5a",
        "task-cpp-l5b",
    ):
        await _approve(task_id)

    blocks = {lesson: _block(roots, lesson) for lesson in (l2, l3, l4, l5)}
    assert {b["state"] for b in blocks.values()} == {lessons.CANDIDATE}
    assert lessons.helped_builds(blocks[l2]) == ["build-cpp-same"]
    assert len(blocks[l2]["helped"]) == 2  # one per task, both in the one build
    assert blocks[l3]["helped"] == []
    assert lessons.helped_builds(blocks[l4]) == ["build-cpp-x1"]
    assert lessons.helped_builds(blocks[l5]) == ["build-cpp-u1", "build-cpp-u2"]


async def test_credited_once_per_task(app) -> None:
    """A task named again after a send-back, approved again, is credited once; a task in no build
    is credited under its own id."""
    roots = await _roots()
    lesson = _lesson(roots, "Pin the clock in tests.")
    await _task("task-cpp-once", None)
    await _named(
        "task-cpp-once", "run-cpp-o1", context_pack.BUILD, context_pack.TASK_NOTES, [lesson]
    )
    await _approve("task-cpp-once")
    async with async_session_factory() as db:
        task = await db.get(Task, "task-cpp-once")
        await context_pack.credit_on_approval(db, P, roots[0], roots[1], task)
        await db.commit()
    helped = _block(roots, lesson)["helped"]
    assert [(h["build"], h["task"]) for h in helped] == [("task:task-cpp-once", "task-cpp-once")]


async def test_a_failure_does_not_refuse_the_approval(app, monkeypatch) -> None:
    roots = await _roots()
    lesson = _lesson(roots, "Log before you raise.")
    await _task("task-cpp-fail", "build-cpp-f")
    await _named(
        "task-cpp-fail", "run-cpp-f", context_pack.BUILD, context_pack.TASK_NOTES, [lesson]
    )

    async def broken(*_args, **_kwargs):
        raise RuntimeError("vault is locked")

    monkeypatch.setattr(context_pack, "credit_on_approval", broken)
    await _approve("task-cpp-fail")
    async with async_session_factory() as db:
        assert (await db.get(Task, "task-cpp-fail")).status == "approved"
    assert _block(roots, lesson)["helped"] == []
