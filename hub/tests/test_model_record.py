"""`every-send-back-says-whose-fault-it-was` FR-8, FR-9: the model record charges a send-back by
its settled side. Work faults go to the builder; a spec fault goes to the model of the last run that
saved the document before its approval."""

from datetime import timedelta

import pytest

from hub.db.models import SendBackFault, SpecDocument, SpecDocumentEvent, Task

from .test_per_model_record import (  # noqa: F401
    OPUS,
    ROUTE,
    SONNET,
    T0,
    P,
    _at,
    _run,
    _seed,
    _send_back,
    _task,
    run_headers,  # noqa: F401
)

HAIKU = "claude-haiku-5-5"


def _fault(move_id, task, side, contested=False):
    return SendBackFault(
        id=f"f-{move_id}",
        project_id=P,
        task_id=task,
        transition_id=move_id,
        side=side,
        decided_by="rule",
        contested=contested,
        basis="seeded",
    )


@pytest.mark.asyncio
async def test_record_charges_only_work_fault_side(app, run_headers):  # noqa: F811
    sides = ["work", "spec", "harness", "merge", "paperwork", "pending", "contested"]
    await _seed(_task("t-m"), *_run("r-m", "t-m", 1, OPUS, 100))
    rows = []
    for number in range(len(sides)):
        rows.append(_send_back(f"m{number}", "t-m", "defect"))
    await _seed(*rows)
    await _seed(
        *[
            _fault(f"m{n}", "t-m", "work" if side == "contested" else side, side == "contested")
            for n, side in enumerate(sides)
        ]
    )
    response = await app.get(ROUTE, headers=run_headers)
    assert response.status_code == 200, response.text
    (row,) = [r for r in response.json()["models"] if r["model"] == OPUS]
    assert row["work_faults"] == 1
    assert row["fault_sides"] == {
        "spec": 1,
        "harness": 1,
        "merge": 1,
        "paperwork": 1,
        "pending": 1,
        "contested": 1,
    }
    # The per-reason-class counts are the send-backs as before.
    assert row["send_backs"]["total"] == 7 and row["send_backs"]["defect"] == 7
    # No document: the spec fault has no author to charge.
    assert row["spec_faults_authored"] == 0


@pytest.mark.asyncio
async def test_no_fault_row_reads_pending_fault_side(app, run_headers):  # noqa: F811
    await _seed(_task("t-m"), *_run("r-m", "t-m", 1, OPUS, 100))
    await _seed(_send_back("m0", "t-m", "defect"))
    response = await app.get(ROUTE, headers=run_headers)
    (row,) = [r for r in response.json()["models"] if r["model"] == OPUS]
    assert row["work_faults"] == 0 and row["fault_sides"]["pending"] == 1


@pytest.mark.asyncio
async def test_a_spec_fault_goes_to_the_last_author_spec_fault(app, run_headers):  # noqa: F811
    approved = T0 + timedelta(minutes=30)
    await _seed(
        SpecDocument(
            id="doc-1",
            project_id=P,
            path="spec/changes/x/spec.json",
            title="x",
            kind="change-spec",
            phase="approved",
            first_approved_at=approved,
        )
    )
    await _seed(
        *_run("r-a", None, 1, OPUS, 10, agent="arch"),
        *_run("r-b", None, 2, SONNET, 10, agent="arch"),
        *_run("r-late", None, 40, HAIKU, 10, agent="arch"),
    )
    for event_id, run_id, minute in (
        ("e-a", "r-a", 1),
        ("e-b", "r-b", 2),
        ("e-late", "r-late", 40),
    ):
        await _seed(
            SpecDocumentEvent(
                id=event_id,
                document_id="doc-1",
                project_id=P,
                kind="content",
                actor_kind="agent",
                actor="arch",
                origin="control",
                run_id=run_id,
                created_at=_at(minute),
            )
        )
    await _seed(
        Task(
            id="t-c",
            project_id=P,
            title="c",
            status="approved",
            created_at=_at(0),
            spec_document_id="doc-1",
        )
    )
    await _seed(*_run("r-c", "t-c", 50, HAIKU, 10, agent="dev"))
    await _seed(_send_back("m1", "t-c", "defect"))
    await _seed(_fault("m1", "t-c", "spec"))

    response = await app.get(ROUTE, headers=run_headers)
    record = {r["model"]: r for r in response.json()["models"]}
    assert record[SONNET]["spec_faults_authored"] == 1
    assert record[SONNET]["operator_spec_faults"] == 1
    assert record.get(OPUS, {}).get("spec_faults_authored", 0) == 0
    assert record[HAIKU]["work_faults"] == 0 and record[HAIKU]["spec_faults_authored"] == 0
    assert record[HAIKU]["fault_sides"]["spec"] == 1
    (marked,) = response.json()["spec_faults"]
    assert marked["operator_approved_document"] is True and marked["authored_by_model"] == SONNET
