"""The one backfill: 'Label past send-backs' (`every-send-back-says-whose-fault-it-was`, task
`classifier`: FR-10, D3).

Send-backs that exist without a side -- as every one did before migration 0203 -- of every reason
class and origin: one press labels each, decided by backfill with the line it rests on, the rule
table first with no model call; the reason class and reason of every send-back are byte-for-byte
unchanged; a second press relabels none.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

import pytest
from sqlalchemy import delete, select

from hub import send_back_classifier
from hub.db.engine import async_session_factory
from hub.db.models import SendBackFault, TaskTransition
from hub.task_transitions import FAULT_PENDING, FAULT_SIDES

from . import test_send_back_sides as sides
from .test_send_back_classifier import BASE, Worker, configure

pytestmark = pytest.mark.asyncio

reviewer = sides.reviewer


def first_line(_id: str, material: str):
    """A worker that answers harness for every send-back, citing its material's first line."""
    line = next((ln for ln in material.splitlines() if ln.strip() and ln != "(none)"), None)
    return ("harness", line) if line else None


async def send_backs() -> List[TaskTransition]:
    async with async_session_factory() as db:
        return list(
            (
                await db.execute(
                    select(TaskTransition)
                    .where(TaskTransition.to_status == "revision_needed")
                    .order_by(TaskTransition.sequence)
                )
            ).scalars()
        )


async def latest_rows() -> Dict[str, List[SendBackFault]]:
    async with async_session_factory() as db:
        rows = (await db.execute(select(SendBackFault).order_by(SendBackFault.sequence))).scalars()
        grouped: Dict[str, List[SendBackFault]] = {}
        for row in rows:
            grouped.setdefault(row.transition_id, []).append(row)
        return grouped


def classes_and_reasons(rows: List[TaskTransition]) -> List[Tuple]:
    return [(r.id, r.reason_class, r.reason, r.note, r.origin) for r in rows]


async def a_history_with_no_sides(app, auth_headers, reviewer, tmp_path) -> List[TaskTransition]:
    """Send-backs by every path -- a reviewer, the checks, the landing queue, PR CI, rejected
    evidence, the operator, loose close -- and then their sides taken away, as before 0203."""
    for path in sides.PATHS.values():
        await path(app, auth_headers, reviewer, tmp_path)
    await send_back_classifier.settled()
    async with async_session_factory() as db:
        await db.execute(delete(SendBackFault))
        await db.commit()
    made = await send_backs()
    assert {r.reason_class for r in made} >= {
        "broken-check",
        "merge-needed",
        "defect",
        "evidence-only",
        None,
    }
    assert {r.origin for r in made} >= {"actor", "checks"}
    return made


async def test_backfill_labels_each_once_and_changes_no_reason(
    app, auth_headers, reviewer, tmp_path, monkeypatch
):
    """backfill-once."""
    await configure(app, auth_headers, enabled=False)  # off: nothing labels them meanwhile
    before = await a_history_with_no_sides(app, auth_headers, reviewer, tmp_path)
    await configure(app, auth_headers)
    fake = Worker(first_line)
    monkeypatch.setattr(send_back_classifier, "run_worker", fake)

    # The button, as the Manager page presses it.
    pressed = await app.post(f"{BASE}/manager/jobs/send-back-classifier/run", headers=auth_headers)
    assert pressed.status_code == 202, pressed.text
    await send_back_classifier.settled()

    rows = await latest_rows()
    for back in before:
        [fault] = rows[back.id]
        assert fault.decided_by == "backfill", (back.reason_class, back.origin)
        assert fault.side in (*FAULT_SIDES, FAULT_PENDING)
        assert fault.basis.strip()
    # The Hub's own merge-needed is a merge by rule, with no model call for it.
    ruled = [b for b in before if b.reason_class == "merge-needed" and b.origin != "actor"]
    assert ruled and all(rows[b.id][0].side == "merge" for b in ruled)
    sent = {i for call in fake.calls for i in sides_in(call["prompt"])}
    assert not sent & {b.id for b in ruled}
    assert len(fake.calls) == 1, "one batch for all of them"
    assert classes_and_reasons(await send_backs()) == classes_and_reasons(before)

    # Again: nothing relabelled. Only the send-backs still pending (nothing in them grounded a
    # label) are offered to the worker again, as the button does with every pending row (D3).
    still_pending = {k for k, v in rows.items() if v[-1].side == FAULT_PENDING}
    again = await send_back_classifier.backfill("proj-test")
    assert again.labelled == [] and again.ruled == 0
    if len(fake.calls) > 1:
        assert set(sides_in(fake.calls[-1]["prompt"])) == still_pending
    assert {k: [r.id for r in v] for k, v in (await latest_rows()).items()} == {
        k: [r.id for r in v] for k, v in rows.items()
    }
    assert classes_and_reasons(await send_backs()) == classes_and_reasons(before)


def sides_in(prompt: str) -> List[str]:
    from .test_send_back_classifier import blocks

    return list(blocks(prompt))


async def test_backfill_also_labels_rows_still_pending_and_leaves_settled_ones(
    app, auth_headers, reviewer, tmp_path, monkeypatch
):
    """D3: the button labels a row still pending (the job was off when it was sent back), as the
    backfill's, citing the operator's own reason; a side already settled is never touched."""
    await configure(app, auth_headers, enabled=False)
    pending = await sides._under_review(app, auth_headers)
    sent = await app.patch(
        f"{sides.TASKS}/{pending}",
        json={"status": "revision_needed", "notes": "The spec names the wrong column."},
        headers=auth_headers,
    )
    assert sent.status_code == 200, sent.text
    settled = await sides._reviewer_path(app, auth_headers, reviewer, tmp_path)
    await send_back_classifier.settled()
    await configure(app, auth_headers)
    fake = Worker(first_line)
    monkeypatch.setattr(send_back_classifier, "run_worker", fake)

    done = await send_back_classifier.backfill("proj-test")

    rows = await latest_rows()
    [reviewed] = rows[(await _back(settled)).id]
    assert (reviewed.side, reviewed.decided_by) == ("work", "reviewer")
    first, labelled = rows[(await _back(pending)).id]
    assert first.side == FAULT_PENDING
    assert (labelled.side, labelled.decided_by) == ("harness", "backfill")
    assert labelled.basis == "reason: The spec names the wrong column."
    assert [entry["transition_id"] for entry in done.labelled] == [(await _back(pending)).id]


async def _back(task_id: str) -> TaskTransition:
    [back] = await sides._send_backs(task_id)
    return back


async def test_the_button_is_refused_while_the_job_is_off(app, auth_headers):
    await configure(app, auth_headers, enabled=False)
    pressed = await app.post(f"{BASE}/manager/jobs/send-back-classifier/run", headers=auth_headers)
    assert pressed.status_code == 409
    assert pressed.json()["detail"]["code"] == "disabled"
