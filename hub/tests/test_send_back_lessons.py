"""Lessons from fixed work and spec send-backs (`lessons-are-items-with-a-trigger-scope-and-life-
cycle`, task `send-back-lessons`, FR-4).

- `work-send-back-derives`: approving a task with a `work` send-back and a `harness` one derives
  exactly one candidate, citing the work send-back and the approval, whose trigger carries the
  send-back's reason class and the task's declared files; none cites the harness send-back.
- `pending-side-derives-nothing`: a send-back whose side is pending, merge or paperwork at
  approval derives nothing and asks no model.
- `late-classified-derives-once`: pending at approval, the classifier settles it to `work` (one
  lesson, one deriver call), then the operator overrules it to `spec` (no second lesson, no call).

The approval goes through `apply_transition`, the one function every approval passes; the deriver's
worker is faked, as in `test_lesson_challenger.py`, and the challenger is left off. The project's
root is the test's own `tmp_path`, where the task's spec document is written.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

from hub import (
    lesson_challenger,
    manager,
    project_workspace,
    send_back_classifier,
    send_back_lessons,
    vault,
)
from hub.db.engine import async_session_factory
from hub.db.models import SendBackFault, SpecDocument, Task, TaskTransition
from hub.spec_documents import write_payload
from hub.task_transition_service import apply_transition
from hub.task_transitions import operator
from hub.worker import WorkerResult, WorkerUsage

from .conftest import TEST_PROJECT_ID

pytestmark = pytest.mark.asyncio

P = TEST_PROJECT_ID
BASE = f"/api/v1/projects/{P}"
HAIKU = "claude-haiku-4-5-20251001"
TASK = "task-sbl"
DOC = "spdoc-sbl"
DOC_PATH = "spec/changes/split-items/spec.json"
FILES = ["calc/split.py", "tests/test_split.py"]
WORK, HARNESS = "ttr-sbl-work", "ttr-sbl-harness"


class Worker:
    """Stands in for `run_worker`: *answer* maps the prompt to the deriver's answer."""

    def __init__(self, answer: Callable[[str], Dict[str, Any]]):
        self.answer = answer
        self.calls: List[Dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> WorkerResult:
        self.calls.append(kwargs)
        await asyncio.sleep(0)
        return WorkerResult(
            "ok",
            parsed=send_back_lessons.Answer(**self.answer(kwargs["prompt"])),
            usage=WorkerUsage(input_tokens=50, output_tokens=12, cost_usd_micros=250),
            duration_ms=5,
        )


def _one_lesson(prompt: str) -> Dict[str, Any]:
    return {
        "lessons": [
            {
                "rule": "Handle the empty input before splitting.",
                "reason": "The reviewer sent split() back for crashing on ''.",
                "example": "assert split('') == []",
                "paths": ["somewhere/else.py"],
                "capability": "not-a-capability-of-this-document",
                "reason_classes": ["defect"],
                "cites": ["ttr-does-not-exist", TASK],
            }
        ]
    }


@pytest.fixture
def worker(monkeypatch):
    def install(answer: Callable[[str], Dict[str, Any]] = _one_lesson) -> Worker:
        fake = Worker(answer)
        monkeypatch.setattr(send_back_lessons, "run_worker", fake)
        return fake

    return install


@pytest.fixture(autouse=True)
def _no_challenge(monkeypatch):
    """The challenger is another task's; here it would only race the reads."""
    monkeypatch.setattr(lesson_challenger, "fire", lambda project_id, lesson_id: None)


@pytest.fixture
async def project(app, auth_headers) -> Dict[str, Any]:
    """The deriver on, with a runner; a task under review whose spec document declares FILES."""
    made = await app.post(
        f"{BASE}/runners",
        json={"name": "deriver", "cli": "claude", "model": HAIKU},
        headers=auth_headers,
    )
    assert made.status_code == 201, made.text
    patched = await app.patch(
        f"{BASE}/manager/jobs/{manager.SEND_BACK_LESSONS}",
        json={"enabled": True, "runner_id": made.json()["id"]},
        headers=auth_headers,
    )
    assert patched.status_code == 200, patched.text
    async with async_session_factory() as db:
        workspace = await project_workspace.resolve_project_workspace(db, P)
        payload = {
            "title": "Split items",
            "kind": "change-spec",
            "tasks": [
                {"key": "other", "title": "Other", "files": ["calc/join.py"]},
                {"key": "t1", "title": "Split", "files": FILES},
            ],
        }
        await asyncio.to_thread(write_payload, workspace, DOC_PATH, payload, {})
        db.add(SpecDocument(id=DOC, project_id=P, path=DOC_PATH, title="Split items"))
        db.add(
            Task(
                id=TASK,
                project_id=P,
                title="Split",
                description="Split a list of items.",
                status="under_review",
                spec_document_id=DOC,
                spec_task_key="t1",
            )
        )
        await db.commit()
    settings = await app.get(f"{BASE}/vault/settings", headers=auth_headers)
    return {
        "root": workspace.root,
        "private": Path(settings.json()["effective_private_location"]),
    }


async def _send_back(transition_id: str, side: str, reason_class: str) -> None:
    """A send-back of TASK with its first fault row: *side*, decided by the reviewer."""
    async with async_session_factory() as db:
        db.add(
            TaskTransition(
                id=transition_id,
                project_id=P,
                task_id=TASK,
                from_status="under_review",
                to_status="revision_needed",
                actor_kind="run",
                actor_agent="QA",
                reason_class=reason_class,
                reason=f"Sent back: {reason_class}.",
            )
        )
        await db.commit()
        db.add(_fault(transition_id, side, "reviewer"))
        await db.commit()


def _fault(transition_id: str, side: str, decided_by: str) -> SendBackFault:
    return SendBackFault(
        id=f"sbf-{transition_id}-{side}-{decided_by}",
        project_id=P,
        task_id=TASK,
        transition_id=transition_id,
        side=side,
        decided_by=decided_by,
        contested=False,
        basis=f"{decided_by} says {side}",
    )


async def _approve() -> str:
    async with async_session_factory() as db:
        task = await db.get(Task, TASK)
        moved = await apply_transition(db, task, "approved", operator())
        assert moved is not None
        await db.commit()
        approval = moved.id
    await send_back_lessons.settled()
    return approval


def _lessons(project) -> List[Dict[str, Any]]:
    return vault.list_lessons(project["root"], project["private"])


async def _firings() -> List[Dict[str, Any]]:
    async with async_session_factory() as db:
        return await manager.list_firings(db, P, job=manager.SEND_BACK_LESSONS)


# ---------------------------------------------------------------------------
# work-send-back-derives
# ---------------------------------------------------------------------------


async def test_a_work_send_back_derives_one_lesson_and_a_harness_one_none(project, worker):
    fake = worker()
    await _send_back(WORK, "work", "defect")
    await _send_back(HARNESS, "harness", "broken-check")

    approval = await _approve()

    [entry] = _lessons(project)
    block = entry["lesson"]
    assert block["state"] == "candidate"
    assert block["cites"][:2] == [WORK, approval]
    assert HARNESS not in block["cites"]
    # A citation naming no record is dropped; one that resolves (the task) is kept.
    assert "ttr-does-not-exist" not in block["cites"] and TASK in block["cites"]
    assert block["trigger"]["reason_classes"][0] == "defect"
    assert block["trigger"]["paths"] == FILES  # the task's declared files, not the model's
    assert block["trigger"]["capability"] is None  # not one the document changes
    assert block["origin"] == {
        "kind": "send-back",
        "build": None,
        "task": TASK,
        "transition": WORK,
        "source": None,
    }
    assert len(fake.calls) == 1
    prompt = fake.calls[0]["prompt"]
    assert WORK in prompt and HARNESS not in prompt and "calc/split.py" in prompt
    [firing] = await _firings()
    assert firing["outcome"] == "written"
    assert firing["trigger"] == send_back_lessons.TASK_APPROVED
    assert firing["lesson"] == entry["id"] and firing["transition"] == WORK


async def test_a_spec_send_back_derives_too(project, worker):
    worker()
    await _send_back(WORK, "spec", "defect")
    await _approve()
    [entry] = _lessons(project)
    assert entry["lesson"]["origin"]["transition"] == WORK


async def test_the_latest_fault_row_is_the_side_that_counts(project, worker):
    """A send-back first called `work` and overruled to `harness` before approval derives none."""
    fake = worker()
    await _send_back(WORK, "work", "defect")
    async with async_session_factory() as db:
        db.add(_fault(WORK, "harness", "operator"))
        await db.commit()
    await _approve()
    assert _lessons(project) == [] and fake.calls == []


async def test_approved_again_derives_no_second_lesson(project, worker):
    """Sent back after approval and approved again: the first send-back keeps its one lesson."""
    fake = worker()
    await _send_back(WORK, "work", "defect")
    await _approve()
    async with async_session_factory() as db:
        task = await db.get(Task, TASK)
        task.status = "under_review"
        await db.commit()
    await _approve()
    assert len(_lessons(project)) == 1 and len(fake.calls) == 1


async def test_no_lesson_answered_writes_nothing(project, worker):
    worker(lambda prompt: {"lessons": []})
    await _send_back(WORK, "work", "defect")
    await _approve()
    assert _lessons(project) == []
    [firing] = await _firings()
    assert firing["outcome"] == "empty"


# ---------------------------------------------------------------------------
# pending-side-derives-nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["pending", "merge", "paperwork"])
async def test_a_pending_merge_or_paperwork_side_derives_nothing(project, worker, side):
    fake = worker()
    await _send_back(WORK, side, "defect")
    await _approve()
    assert _lessons(project) == []
    assert fake.calls == []
    assert await _firings() == []  # no run announced either


async def test_the_job_off_derives_nothing(app, auth_headers, project, worker):
    fake = worker()
    patched = await app.patch(
        f"{BASE}/manager/jobs/{manager.SEND_BACK_LESSONS}",
        json={"enabled": False},
        headers=auth_headers,
    )
    assert patched.status_code == 200, patched.text
    await _send_back(WORK, "work", "defect")
    await _approve()
    assert _lessons(project) == [] and fake.calls == []


# ---------------------------------------------------------------------------
# late-classified-derives-once
# ---------------------------------------------------------------------------


class Labeller:
    """Stands in for the classifier's `run_worker`: labels every send-back it is shown `work`,
    citing the first line of its material."""

    async def __call__(self, **kwargs: Any) -> WorkerResult:
        from .test_send_back_classifier import blocks

        labels = [
            send_back_classifier.Label(
                transition_id=tid, side="work", cited_line=material.splitlines()[0]
            )
            for tid, material in blocks(kwargs["prompt"]).items()
        ]
        return WorkerResult(
            "ok",
            parsed=send_back_classifier.Labels(labels=labels),
            usage=WorkerUsage(input_tokens=10, output_tokens=3, cost_usd_micros=50),
            duration_ms=2,
        )


async def test_a_side_settled_after_approval_derives_once(
    app, auth_headers, project, worker, monkeypatch
):
    fake = worker()
    made = await app.post(
        f"{BASE}/runners",
        json={"name": "classifier", "cli": "claude", "model": HAIKU},
        headers=auth_headers,
    )
    patched = await app.patch(
        f"{BASE}/manager/jobs/{manager.SEND_BACK_CLASSIFIER}",
        json={"enabled": True, "runner_id": made.json()["id"]},
        headers=auth_headers,
    )
    assert patched.status_code == 200, patched.text
    monkeypatch.setattr(send_back_classifier, "run_worker", Labeller())

    await _send_back(WORK, "pending", "defect")
    approval = await _approve()
    assert _lessons(project) == [] and fake.calls == []

    # The classifier settles the side to work, after the approval.
    await send_back_classifier.classify(P, [WORK], trigger=send_back_classifier.PENDING)
    await send_back_lessons.settled()
    [entry] = _lessons(project)
    assert entry["lesson"]["cites"][:2] == [WORK, approval]
    assert len(fake.calls) == 1
    [firing] = await _firings()
    assert firing["trigger"] == send_back_lessons.SIDE_SETTLED

    # The operator overrules it to spec: still work-or-spec, but this send-back has its lesson.
    async with async_session_factory() as db:
        await send_back_classifier.overrule(db, P, TASK, WORK, "spec", "The spec never said.")
    await send_back_lessons.settled()
    assert [e["id"] for e in _lessons(project)] == [entry["id"]]
    assert len(fake.calls) == 1
    assert len(await _firings()) == 1


async def test_an_overrule_to_work_after_approval_derives(project, worker):
    """The operator settling a pending side is a settle too."""
    fake = worker()
    await _send_back(WORK, "pending", "defect")
    await _approve()
    async with async_session_factory() as db:
        await send_back_classifier.overrule(db, P, TASK, WORK, "work", "The builder missed it.")
    await send_back_lessons.settled()
    assert len(_lessons(project)) == 1 and len(fake.calls) == 1


async def test_a_side_settled_before_approval_waits_for_it(project, worker):
    """Settled to work while the task is still in revision: nothing until it is approved."""
    fake = worker()
    await _send_back(WORK, "pending", "defect")
    async with async_session_factory() as db:
        await send_back_classifier.overrule(db, P, TASK, WORK, "work", "The builder missed it.")
    await send_back_lessons.settled()
    assert _lessons(project) == [] and fake.calls == []
    await _approve()
    assert len(_lessons(project)) == 1 and len(fake.calls) == 1
