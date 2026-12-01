"""Landed is final, and a task with nothing to land is done
(`a-pull-request-build-lands-every-task-without-hand-repairs-and-says-truthfully-what-landed`,
task `landed-stays-landed`).

FR-4 landed-is-final (`-k landed_pr_task_not_reopened`, `-k landed_direct_task_not_reopened`),
FR-5 merged-pr-retry-refused (`-k merged_pr_retry_refused`), FR-6 pr-merge-lands-every-pushed-task
(`-k merge_lands_tasks_with_later_rows`), FR-7 no-commit-nothing-to-land (`-k no_commit_task_done`).

The PR builds use the harness of `test_a_build_lands_as_one_pull_request_push.py`: real git against
a local bare repository standing in for GitHub, the GitHub CLI answered by a fake. GitHub's merge is
a real merge commit pushed to the bare repository's main, and the Hub notices it through its own
read of the PR (`pull_requests.ask` -> `read_pr` -> `_apply`), in the shape `gh pr view` answers.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from hub import landing_queue, pull_requests, worktrees
from hub.db.engine import async_session_factory
from hub.db.models import Task, TaskLanding

from .test_a_build_has_a_driver_a_level_and_its_people import (
    _tasks_by_key,
    author_headers,  # noqa: F401 -- a fixture
)
from .test_a_build_lands_as_one_pull_request_push import (
    _approve,
    _build_row,
    _latest,
    _pr_build,
    _remote,
    _status,
    _work,
)
from .test_a_stalled_project_wakes_the_mender import MENDER_LAND, mender_run
from .test_task_integration import (  # noqa: F401  (builder is a fixture)
    AGENT_BRANCH,
    TASKS,
    accept_evidence,
    approve,
    builder,
    commit_on_branch,
    git,
    linked_task,
    make_document,
    make_repo,
    set_main_branch,
)

RETRY = TASKS + "/{}/integrations/retry"


async def _count(task_id):
    async with async_session_factory() as db:
        return (
            await db.execute(
                select(func.count()).select_from(TaskLanding).where(TaskLanding.task_id == task_id)
            )
        ).scalar_one()


async def _unlanded():
    async with async_session_factory() as db:
        return await landing_queue.unlanded(db, Task.project_id == "proj-test")


def _merge_on_github(repo, bare, fake, build_id, number=1):
    """What `gh pr merge --merge` does: a merge commit of the build branch onto GitHub's main,
    and the PR answering MERGED with it."""
    branch = pull_requests.build_branch_name(build_id)
    main = _remote(bare, "refs/heads/main")
    head = _remote(bare, f"refs/heads/{branch}")
    tree = git(repo, "rev-parse", f"{head}^{{tree}}").stdout.strip()
    merge = git(
        repo, "commit-tree", tree, "-p", main, "-p", head, "-m", f"Merge pull request #{number}"
    ).stdout.strip()
    git(repo, "push", "-q", str(bare), f"{merge}:refs/heads/main")
    fake.prs[number]["state"] = "MERGED"
    fake.prs[number]["mergeCommit"] = {"oid": merge}
    return merge


async def _pushed_both(app, auth_headers, run_headers, bind_project_workspace, tmp_path, mp):
    repo, bare, fake, build_id = await _pr_build(
        app, auth_headers, run_headers, bind_project_workspace, tmp_path, mp
    )
    tasks = await _tasks_by_key()
    await _work(repo, tasks["t1"], "alpha.py", "a = 1\n")
    await _approve(tasks["t1"])
    await _work(repo, tasks["t2"], "beta.py", "b = 1\n")
    await _approve(tasks["t2"])
    for task in tasks.values():
        assert (await _latest(task.id)).state == pull_requests.PUSHED, (
            await _build_row(build_id)
        ).pr_error
    return repo, bare, fake, build_id, tasks


# --- landed-pr-task-not-reopened (FR-4) ----------------------------------------------------------


@pytest.mark.asyncio
async def test_landed_pr_task_not_reopened_by_the_retry_route_or_the_mender(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    repo, bare, fake, build_id, tasks = await _pushed_both(
        app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch
    )
    merge = _merge_on_github(repo, bare, fake, build_id)
    await pull_requests.ask("proj-test", build_id)
    t1 = tasks["t1"]
    landed = await _latest(t1.id)
    assert landed.state == landing_queue.LANDED and landed.landed_sha == merge
    before = await _count(t1.id)
    expected = f"Task {t1.display_id} already landed in pull request #1 as {merge[:12]}."

    retried = await app.post(RETRY.format(t1.id), headers=auth_headers)
    assert retried.status_code == 409, retried.text
    assert retried.json()["detail"] == expected

    mender = await mender_run()
    plain = await app.post(MENDER_LAND.format(t1.id), json={}, headers=mender)
    assert plain.status_code == 409, plain.text
    assert plain.json()["detail"] == expected
    tip = git(repo, "rev-parse", f"refs/heads/{worktrees.task_branch_name(t1.id)}").stdout.strip()
    resolved = await app.post(MENDER_LAND.format(t1.id), json={"commit": tip}, headers=mender)
    assert resolved.status_code == 409, resolved.text
    assert resolved.json()["detail"] == expected

    assert await _count(t1.id) == before, "no landing record is added"
    after = await _latest(t1.id)
    assert (after.id, after.state) == (landed.id, landing_queue.LANDED)
    assert t1.id not in await _unlanded()


# --- landed-direct-task-not-reopened (FR-4) ------------------------------------------------------


@pytest.mark.asyncio
async def test_landed_direct_task_not_reopened_by_a_retry(
    app, auth_headers, builder, tmp_path  # noqa: F811
):
    make_repo(tmp_path)
    await make_document(app, auth_headers, builder)
    await set_main_branch("main")
    commit_on_branch(tmp_path, AGENT_BRANCH, "feature.py", "print('hi')\n")
    task = await linked_task(app, auth_headers)
    await accept_evidence(app, auth_headers, builder, task_id=task)
    git(tmp_path, "checkout", "-q", "main")
    approved = await approve(app, auth_headers, task)
    assert approved.status_code == 200, approved.text
    landed = await _latest(task)
    assert landed.state == landing_queue.LANDED and landed.landed_sha
    async with async_session_factory() as db:
        display = (await db.get(Task, task)).display_id
    before = await _count(task)

    retried = await app.post(RETRY.format(task), headers=auth_headers)

    assert retried.status_code == 409, retried.text
    assert retried.json()["detail"] == (
        f"Task {display} already landed on main as {landed.landed_sha[:12]}."
    )
    assert await _count(task) == before, "no landing record is added"
    assert (await _latest(task)).id == landed.id
    assert task not in await _unlanded()


# --- merged-pr-retry-refused (FR-5) --------------------------------------------------------------


@pytest.mark.asyncio
async def test_merged_pr_retry_refused_for_a_task_sent_back_before_the_merge(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    repo, bare, fake, build_id = await _pr_build(
        app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch
    )
    tasks = await _tasks_by_key()
    t1, t2 = tasks["t1"], tasks["t2"]
    await _work(repo, t1, "alpha.py", "a = 1\n")
    await _approve(t1)
    # t2, branched from main, edits what t1 pushed: sent back as merge-needed before any push.
    await _work(repo, t2, "alpha.py", "a = 'x'\n")
    await _approve(t2)
    assert await _status(t2.id) == "revision_needed"
    sent_back = await _latest(t2.id)
    assert sent_back.state == landing_queue.SENT_BACK and not sent_back.landed_sha
    _merge_on_github(repo, bare, fake, build_id)
    await pull_requests.ask("proj-test", build_id)
    before = await _count(t2.id)

    retried = await app.post(RETRY.format(t2.id), headers=auth_headers)
    assert retried.status_code == 409, retried.text
    assert retried.json()["detail"] == (
        "The build's pull request #1 merged; nothing more lands in it."
    )
    # Approved again, it is still refused, and a landing reaching the merged PR records nothing.
    async with async_session_factory() as db:
        row = await db.get(Task, t2.id)
        row.status = "approved"
        await db.commit()
    retried = await app.post(RETRY.format(t2.id), headers=auth_headers)
    assert retried.status_code == 409, retried.text
    assert "#1 merged" in retried.json()["detail"]
    async with async_session_factory() as db:
        task = await db.get(Task, t2.id)
        landing_queue.stage(db, task, actor_kind="operator", actor="", kind="retry", targets=[])
        await db.commit()
    await landing_queue.drain("proj-test")

    assert await _count(t2.id) == before, "no landing record is added"
    assert (await _latest(t2.id)).id == sent_back.id


# --- merge-lands-tasks-with-later-rows (FR-6) ----------------------------------------------------


@pytest.mark.asyncio
async def test_merge_lands_tasks_with_later_rows_after_their_push(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    repo, bare, fake, build_id, tasks = await _pushed_both(
        app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch
    )
    t1, t2 = tasks["t1"], tasks["t2"]
    # After t1's push, later records that did not land: what a retry or a refused attempt left
    # before this change ("the build's pull request was merged", LOCDN).
    async with async_session_factory() as db:
        for n in range(2):
            db.add(
                TaskLanding(
                    id=f"land-later-{n}",
                    project_id="proj-test",
                    task_id=t1.id,
                    state=landing_queue.NOT_LANDED,
                    kind="retry",
                    order_key=0.0,
                    reason="the build's pull request was merged on GitHub",
                    ended_at=datetime.now(timezone.utc),
                )
            )
        await db.commit()
    assert t1.id in await _unlanded()

    merge = _merge_on_github(repo, bare, fake, build_id)
    await pull_requests.ask("proj-test", build_id)

    for task in (t1, t2):
        latest = await _latest(task.id)
        assert latest.state == landing_queue.LANDED, (task.display_id, latest.reason)
        assert latest.landed_sha == merge
        assert latest.reason == f"merged on GitHub in pull request #1 as {merge[:12]}"
    assert not await _unlanded(), "no pushed task is listed as approved and not landed"
    async with async_session_factory() as db:
        later = await db.get(TaskLanding, "land-later-0")
        assert later.state == landing_queue.NOT_LANDED, "the history of what happened is kept"

    # Noticing the merge again changes nothing.
    counts = [await _count(task.id) for task in (t1, t2)]
    await pull_requests._apply(build_id, {"state": pull_requests.MERGED, "merge_commit": merge})
    assert [await _count(task.id) for task in (t1, t2)] == counts


# --- no-commit-task-done (FR-7) ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_commit_task_done_in_a_pull_request_build(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    repo, bare, fake, build_id = await _pr_build(
        app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch
    )
    tasks = await _tasks_by_key()
    t1, t2 = tasks["t1"], tasks["t2"]
    await _work(repo, t1, "alpha.py", "a = 1\n")
    await _approve(t1)
    # t2's approval names no commit of its work.
    await _approve(t2)

    latest = await _latest(t2.id)
    assert latest.state == landing_queue.NOT_LANDED
    assert latest.reason == pull_requests.NOTHING_TO_PUSH
    assert "nothing to land" in latest.reason
    assert landing_queue.is_done(latest.state, latest.reason)
    assert t2.id not in await _unlanded()
    assert (await _build_row(build_id)).pr_error is None, "not a fault on the build"
    # It no longer holds the PR in draft, and the description says nothing is there to land.
    pr = fake.prs[1]
    assert pr["isDraft"] is False
    assert f"{t2.display_id} {t2.title}: approved, nothing to land" in pr["body"]
