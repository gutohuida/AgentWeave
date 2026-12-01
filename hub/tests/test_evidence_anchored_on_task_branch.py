"""Evidence for a task is anchored on that task's own branch (FR-8, FR-9).

The footprint is taken from the recording run's own checkout whatever task the evidence names, so a
run on task T recording for task U named T's commit, and approving U then landed T's work. Both
seams are driven with real task checkouts on their real task branches, through the recording route
and through `restamp_run_footprints`.
"""

import pytest
from sqlalchemy import select

from hub import requirement_evidence, worktrees
from hub.db.engine import async_session_factory
from hub.db.models import EvidenceFootprint, RequirementEvidence, Run

from .test_evidence_footprint_root import (
    _REAL_ENSURE_TASK_WORKTREE,
    AGENT_EVIDENCE,
    _record_workspace_dir,
    builder,  # noqa: F401 - a fixture, used by name
    commit_in,
    head_of,
    init_repo,
    make_document,
)

TASK_T = "task-aa11bb22cc33"
TASK_U = "task-dd44ee55ff66"


async def rows() -> list:
    async with async_session_factory() as session:
        return (
            await session.execute(
                select(RequirementEvidence, EvidenceFootprint)
                .outerjoin(
                    EvidenceFootprint, EvidenceFootprint.evidence_id == RequirementEvidence.id
                )
                .order_by(RequirementEvidence.produced_at)
            )
        ).all()


async def bind_run_to(task_id) -> None:
    async with async_session_factory() as session:
        (await session.get(Run, "run-fp")).task_id = task_id
        await session.commit()


async def two_task_checkouts(repo):
    """T's and U's checkouts, each with a commit of its own the other's branch does not hold."""
    t_checkout = _REAL_ENSURE_TASK_WORKTREE(repo, TASK_T, head_of(repo), ())
    u_checkout = _REAL_ENSURE_TASK_WORKTREE(repo, TASK_U, head_of(repo), ())
    t_commit = commit_in(t_checkout, "t_work.py", "T's work\n")
    u_commit = commit_in(u_checkout, "u_work.py", "U's work\n")
    return t_checkout, t_commit, u_checkout, u_commit


@pytest.mark.asyncio
async def test_evidence_off_the_tasks_branch_is_refused(
    app, auth_headers, builder, bind_project_workspace, tmp_path  # noqa: F811
):
    """evidence-off-branch-refused: a run in T's checkout records naming U."""
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    t_checkout, t_commit, _u, _uc = await two_task_checkouts(repo)
    await _record_workspace_dir("run-fp", t_checkout)
    await bind_run_to(TASK_T)
    await make_document(app, auth_headers, builder)

    refused = await app.post(
        AGENT_EVIDENCE,
        json={"identifier": "FR-1", "summary": "ran U's tests", "task_id": TASK_U},
        headers=builder,
    )

    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "evidence_off_task_branch"
    assert t_commit[:12] in detail["message"]
    assert worktrees.task_branch_name(TASK_U) in detail["message"]
    assert "not on" in detail["message"]
    assert await rows() == []


@pytest.mark.asyncio
async def test_evidence_on_the_tasks_branch_is_recorded_against_that_commit(
    app, auth_headers, builder, bind_project_workspace, tmp_path  # noqa: F811
):
    """evidence-on-branch-anchored: a run not bound to U, whose checkout is on U's branch."""
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    _t, _tc, u_checkout, u_commit = await two_task_checkouts(repo)
    await _record_workspace_dir("run-fp", u_checkout)
    await bind_run_to(None)
    await make_document(app, auth_headers, builder)

    recorded = await app.post(
        AGENT_EVIDENCE,
        json={"identifier": "FR-1", "summary": "ran U's tests", "task_id": TASK_U},
        headers=builder,
    )

    assert recorded.status_code == 201, recorded.text
    [(evidence, footprint)] = await rows()
    assert evidence.task_id == TASK_U
    assert footprint.commit_sha == u_commit
    assert footprint.branch == worktrees.task_branch_name(TASK_U)


@pytest.mark.asyncio
async def test_a_task_with_no_branch_and_no_task_are_recorded_as_before(
    app, auth_headers, builder, bind_project_workspace, tmp_path  # noqa: F811
):
    """evidence-without-branch-unchanged: U has no branch here, and the second piece names no task."""
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    t_checkout = _REAL_ENSURE_TASK_WORKTREE(repo, TASK_T, head_of(repo), ())
    t_commit = commit_in(t_checkout, "t_work.py", "T's work\n")
    await _record_workspace_dir("run-fp", t_checkout)
    await bind_run_to(None)
    await make_document(app, auth_headers, builder)

    for task_id in (TASK_U, None):
        body = {"identifier": "FR-1", "summary": f"ran the tests for {task_id}"}
        if task_id:
            body["task_id"] = task_id
        recorded = await app.post(AGENT_EVIDENCE, json=body, headers=builder)
        assert recorded.status_code == 201, recorded.text

    recorded_rows = await rows()
    assert [evidence.task_id for evidence, _ in recorded_rows] == [TASK_U, None]
    assert {footprint.commit_sha for _, footprint in recorded_rows} == {t_commit}


@pytest.mark.asyncio
async def test_restamp_moves_only_the_rows_whose_task_branch_holds_the_final_commit(
    app, auth_headers, builder, bind_project_workspace, tmp_path  # noqa: F811
):
    """restamp-skips-other-tasks: the run's own row for T moves; its row for U keeps its commit."""
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    base = head_of(repo)
    # Both branches start at the base commit, so evidence recorded there is on both.
    t_checkout = _REAL_ENSURE_TASK_WORKTREE(repo, TASK_T, base, ())
    _REAL_ENSURE_TASK_WORKTREE(repo, TASK_U, base, ())
    await _record_workspace_dir("run-fp", t_checkout)
    await bind_run_to(TASK_T)
    await make_document(app, auth_headers, builder)

    for task_id in (TASK_T, TASK_U):
        recorded = await app.post(
            AGENT_EVIDENCE,
            json={"identifier": "FR-1", "summary": f"ran {task_id}'s tests", "task_id": task_id},
            headers=builder,
        )
        assert recorded.status_code == 201, recorded.text

    final = commit_in(t_checkout, "t_work.py", "T's work\n")
    async with async_session_factory() as session:
        moved = await requirement_evidence.restamp_run_footprints(
            session, project_id="proj-test", run_id="run-fp", root=t_checkout, commit_sha=final
        )
        await session.commit()

    assert moved == 1
    by_task = {evidence.task_id: footprint.commit_sha for evidence, footprint in await rows()}
    assert by_task == {TASK_T: final, TASK_U: base}
