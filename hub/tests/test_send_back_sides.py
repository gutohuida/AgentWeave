"""Every send-back stores its side (`every-send-back-says-whose-fault-it-was`, task
`side-recorded`: FR-1, FR-2, FR-3, FR-6, FR-11).

A move to `revision_needed` writes its first `send_back_faults` row in the same transaction, on
every path that sends work back: a reviewer (who must name the side), the project's checks, the
landing queue, pull-request CI, rejected evidence, the operator (who may) and loose close. Where
the side is plain the Hub sets it by rule; otherwise it is `pending`, with the fact that made it
pending as its basis. Task history shows it.
"""

from __future__ import annotations

import typing

import pytest
from sqlalchemy import func, select

from hub import landing_queue, mcp_server, project_checks
from hub.api.v1 import agents as agent_routes
from hub.api.v1.spec import _reopen_an_approved_task
from hub.db.engine import async_session_factory
from hub.db.models import (
    RequirementEvidence,
    SendBackFault,
    Task,
    TaskLanding,
    TaskTransition,
    WorkerInvocation,
)
from hub.task_transitions import FAULT_DECIDERS, FAULT_PENDING, FAULT_SIDES

from . import test_every_send_back_says_why as says_why
from .test_check_runs_that_did_not_judge_the_work import (
    _conflicting_main,
    _settle,
    conflict_after_hand_in,
)
from .test_checks_run_before_review import (
    TASK,
    _builder_task,
    _complete,
    _configure,
    _lint,
)
from .test_every_send_back_says_why import (
    AGENT_TASKS,
    _a_failed_run_with_confirmation,
    _under_review,
)
from .test_task_integration import TASKS

pytestmark = pytest.mark.asyncio

#: The reviewer's running turn and its credentials, as the send-back-reason tests have it.
reviewer = says_why.reviewer

NOTES = "The drive script stops at setup: its fixture never starts the Hub, so no check is reached."


# --- reading what was stored ----------------------------------------------------------------------


async def _send_backs(task_id: str):
    async with async_session_factory() as db:
        return list(
            (
                await db.execute(
                    select(TaskTransition)
                    .where(
                        TaskTransition.task_id == task_id,
                        TaskTransition.to_status == "revision_needed",
                    )
                    .order_by(TaskTransition.sequence)
                )
            ).scalars()
        )


async def _faults(transition_id: str):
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


async def _only_fault(task_id: str) -> SendBackFault:
    """The one send-back of *task_id* and its one fault row."""
    [back] = await _send_backs(task_id)
    [fault] = await _faults(back.id)
    assert fault.task_id == task_id and fault.project_id == back.project_id
    return fault


def _assert_well_formed(fault: SendBackFault) -> None:
    assert fault.side in (*FAULT_SIDES, FAULT_PENDING), fault.side
    assert fault.decided_by in FAULT_DECIDERS, fault.decided_by
    assert (fault.basis or "").strip(), "a fault side always rests on a sentence or a line"


async def _count(model) -> int:
    async with async_session_factory() as db:
        return (await db.execute(select(func.count()).select_from(model))).scalar_one()


async def _set_status(task_id: str, status: str) -> None:
    async with async_session_factory() as db:
        (await db.get(Task, task_id)).status = status
        await db.commit()


# --- each path, as the code that makes it ---------------------------------------------------------


async def _reviewer_path(app, auth_headers, reviewer_headers, tmp_path) -> str:
    task = await _under_review(app, auth_headers)
    sent = await app.patch(
        f"{AGENT_TASKS}/{task}",
        json={
            "status": "revision_needed",
            "reason_class": "broken-check",
            "fault_side": "work",
            "notes": NOTES,
        },
        headers=reviewer_headers,
    )
    assert sent.status_code == 200, sent.text
    return task


async def _checks_path(app, auth_headers, reviewer_headers, tmp_path) -> str:
    run_id = await _a_failed_run_with_confirmation(tmp_path, 1)
    assert await project_checks.return_failed_work(run_id) is True
    return TASK


async def _approved_with_landing(app, auth_headers, title: str) -> tuple:
    created = await app.post(TASKS, json={"title": title}, headers=auth_headers)
    assert created.status_code == 201, created.text
    task = created.json()["id"]
    await _set_status(task, "approved")
    landing_id = f"land-{task[-8:]}"
    async with async_session_factory() as db:
        db.add(
            TaskLanding(
                id=landing_id,
                project_id="proj-test",
                task_id=task,
                kind="approval",
                order_key=1,
                targets=[],
            )
        )
        await db.commit()
    return task, landing_id


async def _landing_path(app, auth_headers, reviewer_headers, tmp_path) -> str:
    task, landing = await _approved_with_landing(app, auth_headers, "Conflicts at landing")
    moved = await landing_queue._send_back(
        landing,
        "batch-sides",
        "Its work no longer merges onto main.",
        "merge-needed",
        "Its work conflicts with main at landing.",
    )
    assert moved is True
    return task


async def _pr_ci_path(app, auth_headers, reviewer_headers, tmp_path) -> str:
    # What `pull_requests` sends when the PR's CI fails at the batch's commit.
    task, landing = await _approved_with_landing(app, auth_headers, "In a red PR")
    moved = await landing_queue._send_back(
        landing,
        "batch-red-ci",
        "The pull request's CI failed at abc1234.",
        "defect",
        "Pull request CI failed at the batch's commit.",
    )
    assert moved is True
    return task


async def _rejected_evidence_path(app, auth_headers, reviewer_headers, tmp_path) -> str:
    created = await app.post(
        TASKS, json={"title": "Approved, then its evidence"}, headers=auth_headers
    )
    task = created.json()["id"]
    await _set_status(task, "approved")
    async with async_session_factory() as db:
        db.add(
            RequirementEvidence(
                id="ev-sides-rejected",
                project_id="proj-test",
                requirement_id="spreq-sides-none",
                digest="d" * 64,
                kind="test_result",
                actor_kind="agent",
                task_id=task,
                review_state="rejected",
            )
        )
        await db.commit()
    async with async_session_factory() as db:
        outcome = await _reopen_an_approved_task(db, "proj-test", "ev-sides-rejected", "rejected")
    assert outcome == {"task": task, "reopened": True}, outcome
    return task


async def _operator_path(app, auth_headers, reviewer_headers, tmp_path) -> str:
    task = await _under_review(app, auth_headers)
    sent = await app.patch(
        f"{TASKS}/{task}", json={"status": "revision_needed"}, headers=auth_headers
    )
    assert sent.status_code == 200, sent.text
    return task


async def _loose_close_path(app, auth_headers, reviewer_headers, tmp_path) -> str:
    created = await app.post(TASKS, json={"title": "Cancel me"}, headers=auth_headers)
    task = created.json()["id"]
    await _set_status(task, "approved")
    closed = await app.post(
        f"{TASKS}/close",
        json={"tasks": [task], "outcome": "cancelled", "reason": "not wanted after all"},
        headers=auth_headers,
    )
    assert closed.status_code == 200, closed.text
    assert [entry["id"] for entry in closed.json()["closed"]] == [task], closed.text
    return task


PATHS = {
    "reviewer": _reviewer_path,
    "checks": _checks_path,
    "landing-queue": _landing_path,
    "pr-ci": _pr_ci_path,
    "rejected-evidence": _rejected_evidence_path,
    "operator": _operator_path,
    "loose-close": _loose_close_path,
}


# --- FR-1 every-path-stores-a-side ---------------------------------------------------------------


@pytest.mark.parametrize("path", sorted(PATHS))
async def test_every_path_stores_a_side(app, auth_headers, reviewer, tmp_path, path):
    task = await PATHS[path](app, auth_headers, reviewer, tmp_path)

    backs = await _send_backs(task)
    assert backs, f"{path} made no send-back"
    for back in backs:
        faults = await _faults(back.id)
        assert faults, f"{path}'s send-back {back.id} has no side"
        _assert_well_formed(faults[0])
        assert faults[0].created_at is not None


# --- FR-2 plain sides by rule --------------------------------------------------------------------


async def test_rule_merge_conflict_is_merge_with_no_worker_call(app, tmp_path, monkeypatch):
    """merge-and-flaky-by-rule, first half: the checks' conflict send-back."""
    conflict_after_hand_in(monkeypatch)
    await _builder_task(tmp_path, content="x = 1\n")
    await _configure([_lint(tmp_path)])
    _conflicting_main(tmp_path)
    workers = await _count(WorkerInvocation)

    completed = await _complete(app)
    assert completed.status_code == 200, completed.text
    await _settle()

    fault = await _only_fault(TASK)
    assert (fault.side, fault.decided_by, fault.contested) == ("merge", "rule", False)
    assert "merge-needed" in fault.basis
    assert await _count(WorkerInvocation) == workers


async def test_rule_flaky_is_harness_with_no_worker_call(app, tmp_path):
    """merge-and-flaky-by-rule, second half: the only own failure passed its confirming re-run."""
    run_id = await _a_failed_run_with_confirmation(tmp_path, 0)
    workers = await _count(WorkerInvocation)

    assert await project_checks.return_failed_work(run_id) is True

    [back] = await _send_backs(TASK)
    assert back.reason_class == "flaky"
    fault = await _only_fault(TASK)
    assert (fault.side, fault.decided_by) == ("harness", "rule")
    assert await _count(WorkerInvocation) == workers


async def test_rule_landing_conflict_is_merge(app, auth_headers, reviewer, tmp_path):
    task = await _landing_path(app, auth_headers, reviewer, tmp_path)
    fault = await _only_fault(task)
    assert (fault.side, fault.decided_by) == ("merge", "rule")


async def test_rule_checks_broken_check_waits_pending_with_its_run_named(
    app, auth_headers, reviewer, tmp_path
):
    """Not plain: the checks' broken-check is pending, its basis naming the check run."""
    run_id = await _a_failed_run_with_confirmation(tmp_path, 1)
    assert await project_checks.return_failed_work(run_id) is True

    fault = await _only_fault(TASK)
    assert (fault.side, fault.decided_by) == (FAULT_PENDING, "rule")
    assert run_id in fault.basis and "awaiting the classifier" in fault.basis


async def test_rejected_evidence_is_paperwork(app, auth_headers, reviewer, tmp_path):
    """rejected-evidence-is-paperwork."""
    task = await _rejected_evidence_path(app, auth_headers, reviewer, tmp_path)
    [back] = await _send_backs(task)
    assert back.reason_class == "evidence-only"
    fault = await _only_fault(task)
    assert (fault.side, fault.decided_by) == ("paperwork", "rule")
    assert "ev-sides-rejected" in fault.basis


async def test_pr_ci_failure_is_pending_never_work_by_rule(app, auth_headers, reviewer, tmp_path):
    """pr-ci-failure-classified (FR-4): stored pending for the classifier."""
    task = await _pr_ci_path(app, auth_headers, reviewer, tmp_path)
    fault = await _only_fault(task)
    assert (fault.side, fault.decided_by) == (FAULT_PENDING, "rule")
    assert "batch-red-ci" in fault.basis and "awaiting the classifier" in fault.basis


# --- FR-3 the reviewer names the side -------------------------------------------------------------


@pytest.mark.parametrize("side", [None, "vibes"])
async def test_reviewer_refused_without_a_valid_side(app, auth_headers, reviewer, side):
    """reviewer-without-side-refused: nothing in the request is applied."""
    task = await _under_review(app, auth_headers)
    async with async_session_factory() as db:
        before = await db.get(Task, task)
        notes_before, status_before = before.notes, before.status
    transitions = await _count(TaskTransition)
    faults = await _count(SendBackFault)
    evidence = await _count(RequirementEvidence)
    body = {"status": "revision_needed", "reason_class": "broken-check", "notes": NOTES}
    if side is not None:
        body["fault_side"] = side

    sent = await app.patch(f"{AGENT_TASKS}/{task}", json=body, headers=reviewer)

    assert sent.status_code == 422, sent.text
    detail = sent.json()["detail"]
    assert detail["code"] == "send_back_needs_a_side"
    for name in ("work", "spec", "harness", "merge", "paperwork"):
        assert name in detail["message"], name
    assert detail["sides"] == list(FAULT_SIDES)
    async with async_session_factory() as db:
        after = await db.get(Task, task)
        assert (after.status, after.notes) == (status_before, notes_before)
    assert await _count(TaskTransition) == transitions
    assert await _count(SendBackFault) == faults
    assert await _count(RequirementEvidence) == evidence


async def test_reviewer_stored_side_with_notes_as_basis(app, auth_headers, reviewer, tmp_path):
    """reviewer-side-stored."""
    task = await _reviewer_path(app, auth_headers, reviewer, tmp_path)

    fault = await _only_fault(task)
    assert (fault.side, fault.decided_by, fault.contested) == ("work", "reviewer", False)
    assert fault.basis == NOTES
    assert fault.actor_agent == "reviewer" and fault.run_id == "run-sendback-r"


async def test_reviewer_stored_the_tool_names_the_side_and_its_values():
    """reviewer-side-stored: the update_task description names fault_side and the five values,
    in the tool's own docstring and in the agent context's operation text."""
    assert typing.get_args(mcp_server.FaultSide) == FAULT_SIDES
    doc = " ".join((mcp_server.update_task.__doc__ or "").split())
    [op] = [op for op in agent_routes._operations() if op.tool == "update_task"]
    for where, text in (("docstring", doc), ("agent context", " ".join(op.text.split()))):
        assert "fault_side" in text, where
        for side in FAULT_SIDES:
            assert f'"{side}"' in text or f"`{side}`" in text, (where, side)
    assert "fault_side" in op.fields and "fault_side=None" in op.args


# --- FR-6 the operator may name it ----------------------------------------------------------------


async def test_operator_names_a_side_or_leaves_it_to_the_classifier(app, auth_headers):
    """operator-names-or-classifier."""
    named = await _under_review(app, auth_headers)
    sent = await app.patch(
        f"{TASKS}/{named}",
        json={
            "status": "revision_needed",
            "fault_side": "spec",
            "notes": "FR-2 says the wrong word.",
        },
        headers=auth_headers,
    )
    assert sent.status_code == 200, sent.text
    fault = await _only_fault(named)
    assert (fault.side, fault.decided_by) == ("spec", "operator")
    assert fault.basis == "FR-2 says the wrong word."

    unnamed = await _under_review(app, auth_headers)
    sent = await app.patch(
        f"{TASKS}/{unnamed}", json={"status": "revision_needed"}, headers=auth_headers
    )
    assert sent.status_code == 200, sent.text
    fault = await _only_fault(unnamed)
    assert (fault.side, fault.decided_by) == (FAULT_PENDING, "rule")
    assert "Operator" in fault.basis and "no side named" in fault.basis


async def test_operator_unknown_side_is_refused(app, auth_headers):
    task = await _under_review(app, auth_headers)
    sent = await app.patch(
        f"{TASKS}/{task}",
        json={"status": "revision_needed", "fault_side": "nobody"},
        headers=auth_headers,
    )
    assert sent.status_code == 422, sent.text
    assert sent.json()["detail"]["code"] == "send_back_needs_a_side"
    async with async_session_factory() as db:
        assert (await db.get(Task, task)).status == "under_review"


async def test_operator_loose_close_may_name_the_side(app, auth_headers):
    created = await app.post(TASKS, json={"title": "Cancel with a side"}, headers=auth_headers)
    task = created.json()["id"]
    await _set_status(task, "approved")
    closed = await app.post(
        f"{TASKS}/close",
        json={"tasks": [task], "outcome": "cancelled", "fault_side": "spec"},
        headers=auth_headers,
    )
    assert closed.status_code == 200, closed.text
    fault = await _only_fault(task)
    assert (fault.side, fault.decided_by) == ("spec", "operator")
    assert fault.basis.strip()


# --- FR-11 the side is visible in task history ----------------------------------------------------


async def test_history_shows_side_who_decided_and_the_contested_mark(app, auth_headers, reviewer):
    """history-shows-side, the route half: a harness side decided by the classifier, and one
    contested, read through task_history (the agent route) and the operator's route alike."""
    classified = await _under_review(app, auth_headers)
    contested = await _under_review(app, auth_headers)
    for task in (classified, contested):
        sent = await app.patch(
            f"{AGENT_TASKS}/{task}",
            json={
                "status": "revision_needed",
                "reason_class": "broken-check",
                "fault_side": "work",
                "notes": NOTES,
            },
            headers=reviewer,
        )
        assert sent.status_code == 200, sent.text
    # Later decisions, as the classifier and a builder's contest write them (task `classifier`).
    async with async_session_factory() as db:
        for n, (task, side, decided_by, is_contest) in enumerate(
            (
                (classified, "harness", "classifier", False),
                (contested, "work", "builder", True),
            )
        ):
            [back] = await _send_backs(task)
            db.add(
                SendBackFault(
                    id=f"sbf-history{n}",
                    project_id="proj-test",
                    task_id=task,
                    transition_id=back.id,
                    side=side,
                    decided_by=decided_by,
                    contested=is_contest,
                    basis="FAILED tests/test_x.py::test_y" if not is_contest else "It was main.",
                    actor_agent=None if not is_contest else "builder",
                )
            )
        await db.commit()

    for task, expected in (
        (classified, ("harness", "classifier", False)),
        (contested, ("work", "builder", True)),
    ):
        agent_view = await app.get(f"{AGENT_TASKS}/{task}/transitions", headers=reviewer)
        operator_view = await app.get(f"{TASKS}/{task}/transitions", headers=auth_headers)
        assert agent_view.status_code == operator_view.status_code == 200
        [row] = [r for r in agent_view.json()["transitions"] if r["to_status"] == "revision_needed"]
        assert row == next(
            r for r in operator_view.json()["transitions"] if r["to_status"] == "revision_needed"
        )
        fault = row["fault"]
        assert (fault["side"], fault["decided_by"], fault["contested"]) == expected
        assert [h["decided_by"] for h in fault["history"]] == ["reviewer", expected[1]]
        assert expected[0] in fault["words"] and expected[1] in fault["words"]
        assert ("contested" in fault["words"]) is expected[2]
        # Every other move carries no fault.
        assert all(
            r["fault"] is None
            for r in agent_view.json()["transitions"]
            if r["to_status"] != "revision_needed"
        )


# --- task `classifier`: queued for the classifier, contest and overrule (FR-4, FR-6, FR-7) -------

BUILDER_TOKEN = "aw_run_sendback-builder"
CONTEST = (
    "The failure is in tests/test_other.py, a file this task never touched; main fails it too."
)


@pytest.fixture
def queued(monkeypatch):
    """What `apply_transition` queued for the classifier once its send-back committed."""
    from hub import send_back_classifier

    seen: list = []

    async def record(project_id, transition_ids, *, trigger):
        seen.append((project_id, list(transition_ids), trigger))

    monkeypatch.setattr(send_back_classifier, "classify_in_background", record)
    return seen


async def test_pr_ci_failure_is_queued_for_the_classifier(
    app, auth_headers, reviewer, tmp_path, queued
):
    """pr-ci-failure-classified: pending, and queued once the send-back commits."""
    from hub import send_back_classifier

    task = await _pr_ci_path(app, auth_headers, reviewer, tmp_path)
    await send_back_classifier.settled()
    [back] = await _send_backs(task)
    assert back.reason_class == "defect"
    assert (await _only_fault(task)).side == FAULT_PENDING
    assert queued == [("proj-test", [back.id], send_back_classifier.PENDING)]


async def test_operator_send_back_queues_the_classifier_only_without_a_side(
    app, auth_headers, queued
):
    """operator-names-or-classifier: a named side is the operator's and is not queued; none is."""
    from hub import send_back_classifier

    named = await _under_review(app, auth_headers)
    sent = await app.patch(
        f"{TASKS}/{named}",
        json={"status": "revision_needed", "fault_side": "spec", "notes": "FR-2 is wrong."},
        headers=auth_headers,
    )
    assert sent.status_code == 200, sent.text
    await send_back_classifier.settled()
    assert queued == []

    unnamed = await _under_review(app, auth_headers)
    sent = await app.patch(
        f"{TASKS}/{unnamed}", json={"status": "revision_needed"}, headers=auth_headers
    )
    assert sent.status_code == 200, sent.text
    await send_back_classifier.settled()
    [back] = await _send_backs(unnamed)
    assert queued == [("proj-test", [back.id], send_back_classifier.PENDING)]


async def test_a_reviewer_side_is_not_queued(app, auth_headers, reviewer, tmp_path, queued):
    from hub import send_back_classifier

    await _reviewer_path(app, auth_headers, reviewer, tmp_path)
    await send_back_classifier.settled()
    assert queued == []


@pytest.fixture
async def builder():
    from hub.agent_auth import hash_run_token
    from hub.db.models import Agent, Run

    async with async_session_factory() as session:
        session.add(Agent(id="ag-sendback-b", project_id="proj-test", name="builder"))
        session.add(
            Run(
                initiator="autonomous",
                id="run-sendback-b",
                project_id="proj-test",
                agent="builder",
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token(BUILDER_TOKEN),
            )
        )
        await session.commit()
    return {"Authorization": f"Bearer {BUILDER_TOKEN}"}


async def test_contest_settle_overrule(app, auth_headers, reviewer, builder, monkeypatch):
    """contest-settle-overrule, the side's half (the model record's is task `record-and-retro`):
    a reviewer's work side, contested by the builder, settled harness by the classifier, overruled
    to work by the operator -- each a row naming who made it; a non-builder's contest is refused."""
    from hub import send_back_classifier

    from .test_send_back_classifier import HAIKU, Worker

    made = await app.post(
        "/api/v1/projects/proj-test/runners",
        json={"name": "classifier", "cli": "claude", "model": HAIKU},
        headers=auth_headers,
    )
    patched = await app.patch(
        "/api/v1/projects/proj-test/manager/jobs/send-back-classifier",
        json={"enabled": True, "runner_id": made.json()["id"]},
        headers=auth_headers,
    )
    assert patched.status_code == 200, patched.text
    fake = Worker(lambda _id, material: ("harness", CONTEST) if CONTEST in material else None)
    monkeypatch.setattr(send_back_classifier, "run_worker", fake)

    task = await _under_review(app, auth_headers)
    async with async_session_factory() as db:
        (await db.get(Task, task)).builder = "builder"
        await db.commit()
    sent = await app.patch(
        f"{AGENT_TASKS}/{task}",
        json={
            "status": "revision_needed",
            "reason_class": "broken-check",
            "fault_side": "work",
            "notes": NOTES,
        },
        headers=reviewer,
    )
    assert sent.status_code == 200, sent.text
    [back] = await _send_backs(task)

    # Not the builder: refused, nothing written.
    refused = await app.patch(
        f"{AGENT_TASKS}/{task}", json={"contest_side": "Not mine either."}, headers=reviewer
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["code"] == "not_the_builder"
    by_operator = await app.patch(
        f"{TASKS}/{task}",
        json={"contest_side": "The operator overrules instead."},
        headers=auth_headers,
    )
    assert by_operator.status_code == 403
    assert len(await _faults(back.id)) == 1

    # The builder contests; the classifier settles it once that commits.
    contested = await app.patch(
        f"{AGENT_TASKS}/{task}", json={"contest_side": CONTEST}, headers=builder
    )
    assert contested.status_code == 200, contested.text
    assert contested.json()["status"] == "revision_needed"
    await send_back_classifier.settled()
    rows = await _faults(back.id)
    assert [(r.side, r.decided_by, r.contested) for r in rows] == [
        ("work", "reviewer", False),
        ("work", "builder", True),
        ("harness", "classifier", False),
    ]
    assert rows[1].basis == CONTEST and rows[1].actor_agent == "builder"
    assert rows[2].basis == CONTEST
    assert len(fake.calls) == 1 and "the builder contests it" in fake.calls[0]["prompt"]

    # The operator overrules it back to work.
    overruled = await app.put(
        f"{TASKS}/{task}/send-backs/{back.id}/side",
        json={"side": "work", "reason": "The other test file is this task's own fixture."},
        headers=auth_headers,
    )
    assert overruled.status_code == 200, overruled.text
    fault = overruled.json()["fault"]
    assert (fault["side"], fault["decided_by"], fault["contested"]) == ("work", "operator", False)
    assert [h["decided_by"] for h in fault["history"]] == [
        "reviewer",
        "builder",
        "classifier",
        "operator",
    ]
    history = await app.get(f"{TASKS}/{task}/transitions", headers=auth_headers)
    [row] = [r for r in history.json()["transitions"] if r["to_status"] == "revision_needed"]
    assert row["fault"]["side"] == "work" and row["fault"]["decided_by"] == "operator"


async def test_contest_needs_a_sent_back_task_and_a_sentence(app, auth_headers, builder):
    created = await app.post(TASKS, json={"title": "Never sent back"}, headers=auth_headers)
    task = created.json()["id"]
    never = await app.patch(f"{AGENT_TASKS}/{task}", json={"contest_side": "x"}, headers=builder)
    assert never.status_code == 409 and never.json()["detail"]["code"] == "no_send_back"
    blank = await app.patch(f"{AGENT_TASKS}/{task}", json={"contest_side": "  "}, headers=builder)
    assert blank.status_code == 422


async def test_overrule_refuses_an_unknown_side_or_a_transition_not_a_send_back(app, auth_headers):
    task = await _under_review(app, auth_headers)
    sent = await app.patch(
        f"{TASKS}/{task}", json={"status": "revision_needed"}, headers=auth_headers
    )
    assert sent.status_code == 200
    [back] = await _send_backs(task)
    unknown = await app.put(
        f"{TASKS}/{task}/send-backs/{back.id}/side", json={"side": "pending"}, headers=auth_headers
    )
    assert unknown.status_code == 422
    missing = await app.put(
        f"{TASKS}/{task}/send-backs/tt-nope/side", json={"side": "work"}, headers=auth_headers
    )
    assert missing.status_code == 404
    assert len(await _faults(back.id)) == 1
