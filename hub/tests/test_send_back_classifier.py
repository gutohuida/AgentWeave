"""The send-back classifier (`every-send-back-says-whose-fault-it-was`, task `classifier`: FR-4,
FR-5, FR-7).

The Hub's own send-back whose side is not plain is stored pending and queued for the classifier
once it commits; the classifier reads the check output and cites a line from it, and a citation
that does not occur there is discarded. Switched off, with no runner, or with a worker that raises,
the send-back happens exactly as before and its side stays pending. The worker is faked, as in
`test_overview_note_job.py`: what is checked is when the Hub fires and what it does with the answer.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional

import pytest
from sqlalchemy import select

from hub import manager, project_checks, send_back_classifier
from hub.db.engine import async_session_factory
from hub.db.models import SendBackFault, Task, TaskCheckRun, TaskTransition
from hub.task_transitions import FAULT_PENDING
from hub.worker import WorkerResult, WorkerUsage

from .conftest import TEST_PROJECT_ID
from .test_checks_run_before_review import TASK
from .test_every_send_back_says_why import _a_failed_run_with_confirmation

pytestmark = pytest.mark.asyncio

P = TEST_PROJECT_ID
BASE = f"/api/v1/projects/{P}"
HAIKU = "claude-haiku-4-5-20251001"
FAILED_LINE = "FAILED tests/test_x.py::test_y"
OUTPUT = (
    "============ test session starts ============\n"
    "collected 12 items\n"
    f"{FAILED_LINE} - AssertionError: 2 != 3\n"
    "============ 1 failed, 11 passed in 0.52s ============"
)

_BLOCK = re.compile(
    r"--- send-back (?P<id>\S+) ---\n.*?material:\n(?P<material>.*?)\n--- end of send-back ",
    re.S,
)


def blocks(prompt: str) -> Dict[str, str]:
    """Each send-back's id and material, as the classifier's prompt states them."""
    return {m["id"]: m["material"] for m in _BLOCK.finditer(prompt)}


class Worker:
    """Stands in for `run_worker`: *answer* maps a send-back's id and material to `(side, line)`."""

    def __init__(self, answer: Callable[[str, str], Optional[tuple]], raises: bool = False):
        self.answer = answer
        self.raises = raises
        self.calls: List[Dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> WorkerResult:
        self.calls.append(kwargs)
        if self.raises:
            raise RuntimeError("the worker blew up")
        labels = []
        for transition_id, material in blocks(kwargs["prompt"]).items():
            said = self.answer(transition_id, material)
            if said is not None:
                labels.append(
                    send_back_classifier.Label(
                        transition_id=transition_id, side=said[0], cited_line=said[1]
                    )
                )
        return WorkerResult(
            "ok",
            parsed=send_back_classifier.Labels(labels=labels),
            usage=WorkerUsage(input_tokens=40, output_tokens=9, cost_usd_micros=300),
            duration_ms=4,
        )


@pytest.fixture
def worker(monkeypatch):
    def install(answer, raises: bool = False) -> Worker:
        fake = Worker(answer, raises=raises)
        monkeypatch.setattr(send_back_classifier, "run_worker", fake)
        return fake

    return install


async def configure(app, auth_headers, *, enabled: bool = True, runner: bool = True) -> None:
    body: Dict[str, Any] = {"enabled": enabled}
    if runner:
        made = await app.post(
            f"{BASE}/runners",
            json={"name": "classifier", "cli": "claude", "model": HAIKU},
            headers=auth_headers,
        )
        assert made.status_code == 201, made.text
        body["runner_id"] = made.json()["id"]
    patched = await app.patch(
        f"{BASE}/manager/jobs/send-back-classifier", json=body, headers=auth_headers
    )
    assert patched.status_code == 200, patched.text


async def checks_send_back(tmp_path, output: str = OUTPUT) -> str:
    """The project's checks send TASK back as broken-check, its check output holding *output*.
    Answers the send-back's transition id, once the classifier has had its turn."""
    run_id = await _a_failed_run_with_confirmation(tmp_path, 1)
    async with async_session_factory() as db:
        run = await db.get(TaskCheckRun, run_id)
        run.results = [{**run.results[0], "output_tail": output}]
        await db.commit()
    assert await project_checks.return_failed_work(run_id) is True
    await send_back_classifier.settled()
    async with async_session_factory() as db:
        back = (
            await db.execute(
                select(TaskTransition).where(
                    TaskTransition.task_id == TASK, TaskTransition.to_status == "revision_needed"
                )
            )
        ).scalar_one()
        assert back.reason_class == "broken-check"
    return back.id


async def faults(transition_id: str) -> List[SendBackFault]:
    async with async_session_factory() as db:
        return list(
            (
                await db.execute(
                    select(SendBackFault)
                    .where(SendBackFault.transition_id == transition_id)
                    .order_by(SendBackFault.sequence)
                )
            ).scalars()
        )


async def firings() -> List[Dict[str, Any]]:
    async with async_session_factory() as db:
        return await manager.list_firings(db, P, job=send_back_classifier.JOB)


async def task_status() -> str:
    async with async_session_factory() as db:
        return (await db.get(Task, TASK)).status


# --- FR-4 grounded ---------------------------------------------------------------------------------


async def test_grounded_label_is_written_by_the_classifier(app, auth_headers, tmp_path, worker):
    """classifier-cites-the-output."""
    await configure(app, auth_headers)
    fake = worker(lambda _id, _material: ("work", FAILED_LINE))

    back = await checks_send_back(tmp_path)

    assert len(fake.calls) == 1
    assert FAILED_LINE in fake.calls[0]["prompt"], "the worker reads the check's output"
    first, labelled = await faults(back)
    assert (first.side, first.decided_by) == (FAULT_PENDING, "rule")
    assert (labelled.side, labelled.decided_by, labelled.basis) == (
        "work",
        "classifier",
        FAILED_LINE,
    )
    assert labelled.contested is False and labelled.job_firing_id
    [firing] = await firings()
    assert firing["outcome"] == "written" and firing["trigger"] == send_back_classifier.PENDING
    assert firing["run_id"] == labelled.job_firing_id
    [label] = firing["labels"]
    assert (label["transition_id"], label["outcome"]) == (back, "labelled")


async def test_ungrounded_label_is_discarded_and_the_side_stays_pending(
    app, auth_headers, tmp_path, worker
):
    """classifier-ungrounded-discarded."""
    await configure(app, auth_headers)
    worker(lambda _id, _material: ("work", "FAILED tests/test_z.py::test_never_ran"))

    back = await checks_send_back(tmp_path)

    [only] = await faults(back)
    assert only.side == FAULT_PENDING
    [firing] = await firings()
    assert firing["outcome"] == "empty" and "Discarded" in firing["detail"]
    assert firing["discarded"] == 1 and firing["labels"][0]["outcome"] == "discarded"


async def test_ungrounded_unknown_side_is_discarded(app, auth_headers, tmp_path, worker):
    await configure(app, auth_headers)
    worker(lambda _id, _material: ("pending", FAILED_LINE))
    back = await checks_send_back(tmp_path)
    [only] = await faults(back)
    assert only.side == FAULT_PENDING


async def test_grounded_means_the_stripped_line_occurs_in_the_material():
    material = f"reason: It failed.\n[hub-tests]\n{OUTPUT}"
    label = send_back_classifier.Label
    assert send_back_classifier.grounded(
        label(transition_id="t", side="work", cited_line=f"  {FAILED_LINE}  "), material
    )
    assert not send_back_classifier.grounded(
        label(transition_id="t", side="work", cited_line=""), material
    )
    assert not send_back_classifier.grounded(
        label(transition_id="t", side="vibes", cited_line=FAILED_LINE), material
    )


# --- FR-5 fails open -------------------------------------------------------------------------------


async def test_fails_open_when_switched_off(app, auth_headers, tmp_path, worker):
    """classifier-off-fails-open: the job off."""
    await configure(app, auth_headers, enabled=False)
    fake = worker(lambda _id, _material: ("work", FAILED_LINE))

    back = await checks_send_back(tmp_path)

    assert await task_status() == "revision_needed"
    [only] = await faults(back)
    assert only.side == FAULT_PENDING
    assert fake.calls == [] and await firings() == []


async def test_fails_open_with_no_runner(app, auth_headers, tmp_path, worker):
    """classifier-off-fails-open: on, but no runner -- recorded as a failed firing."""
    await configure(app, auth_headers, runner=False)
    fake = worker(lambda _id, _material: ("work", FAILED_LINE))

    back = await checks_send_back(tmp_path)

    assert await task_status() == "revision_needed"
    [only] = await faults(back)
    assert only.side == FAULT_PENDING
    assert fake.calls == []
    [firing] = await firings()
    assert firing["outcome"] == "failed" and "no runner" in firing["detail"]


async def test_fails_open_when_the_worker_raises(app, auth_headers, tmp_path, worker):
    """classifier-off-fails-open: a worker that raises."""
    await configure(app, auth_headers)
    worker(lambda _id, _material: ("work", FAILED_LINE), raises=True)

    back = await checks_send_back(tmp_path)

    assert await task_status() == "revision_needed"
    [only] = await faults(back)
    assert only.side == FAULT_PENDING
    [firing] = await firings()
    assert firing["outcome"] == "failed" and "blew up" in firing["detail"]


async def test_fails_open_when_the_worker_fails(app, auth_headers, tmp_path, monkeypatch):
    await configure(app, auth_headers)

    async def failing(**kwargs):
        return WorkerResult("failed", error="exit 1")

    monkeypatch.setattr(send_back_classifier, "run_worker", failing)
    back = await checks_send_back(tmp_path)
    [only] = await faults(back)
    assert only.side == FAULT_PENDING
    [firing] = await firings()
    assert firing["outcome"] == "failed"


async def test_a_plain_side_is_never_sent_to_the_classifier(app, auth_headers, tmp_path, worker):
    """A flaky send-back is harness by rule: nothing is queued, nothing spawned."""
    await configure(app, auth_headers)
    fake = worker(lambda _id, _material: ("work", FAILED_LINE))
    run_id = await _a_failed_run_with_confirmation(tmp_path, 0)
    assert await project_checks.return_failed_work(run_id) is True
    await send_back_classifier.settled()
    assert fake.calls == [] and await firings() == []


async def test_the_job_is_listed_with_its_button(app, auth_headers):
    listed = await app.get(f"{BASE}/manager/jobs", headers=auth_headers)
    [job] = [j for j in listed.json()["jobs"] if j["key"] == "send-back-classifier"]
    assert job["title"] == "Send-back classifier"
    assert job["firing_choice"]["button"] == "Label past send-backs"
