"""A pull-request build's pushes keep its history, and a send-back names what to merge
(`a-pull-request-build-lands-every-task-without-hand-repairs-and-says-truthfully-what-landed`,
task `push-keeps-history`).

FR-1 pushes-keep-history (`-k history_kept`, `-k squashed`), FR-2 no-push-time-squash
(`-k ignored_by_route`; the settings page has no control for it, `GeneralSettings.tsx`), FR-3
send-back-names-what-to-merge (`-k names_the_build_branch`, `-k names_main`).

The harness of `test_a_build_lands_as_one_pull_request_push.py`: real git against a local bare
repository standing in for GitHub, the GitHub CLI answered by a fake. Every build here has the
retired `pr_single_commit` stored as on, which must change nothing.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from hub import landing_queue, pull_requests, worktrees
from hub.db.engine import async_session_factory
from hub.db.models import Build, Task, TaskLanding, TaskTransition

from .test_a_build_has_a_driver_a_level_and_its_people import (
    _move,
    _tasks_by_key,
    author_headers,  # noqa: F401 -- a fixture
)
from .test_a_build_lands_as_one_pull_request import SETTINGS
from .test_a_build_lands_as_one_pull_request_push import (
    _approve,
    _build_row,
    _evidence,
    _latest,
    _pr_build,
    _push_to_main,
    _remote,
    _status,
    _work,
)
from .test_task_integration import git


async def _build(app, auth_headers, run_headers, bind_project_workspace, tmp_path, monkeypatch):
    return await _pr_build(
        app,
        auth_headers,
        run_headers,
        bind_project_workspace,
        tmp_path,
        monkeypatch,
        pr_single_commit=True,
    )


async def _work_on_top_of(repo, task, under, filename, content, *, n=0):
    """The builder's commit on *task*'s branch, branched from commit *under* (a prerequisite's
    work brought in), and its evidence."""
    branch = worktrees.task_branch_name(task.id)
    git(repo, "checkout", "-q", "-b", branch, under)
    (repo / filename).write_text(content, encoding="utf-8")
    git(repo, "add", filename)
    git(repo, "commit", "-q", "-m", f"work on {filename}")
    tip = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    await _evidence(task.id, tip, n)
    return tip


def _is_ancestor(repo, ancestor, descendant):
    return git(repo, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def _local(repo, branch):
    return git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").stdout.strip()


async def _merge_needed_reason(task_id):
    async with async_session_factory() as db:
        (moved,) = (
            (
                await db.execute(
                    select(TaskTransition).where(
                        TaskTransition.task_id == task_id,
                        TaskTransition.to_status == "revision_needed",
                    )
                )
            )
            .scalars()
            .all()
        )
        notes = (await db.get(Task, task_id)).notes
    return moved.reason_class, notes


def _squash_as_before(repo, bare, branch, main):
    """What the Hub's push made before push-time squash was removed: one commit on main holding
    the pushed tree, force-pushed, and the local build branch reset to it."""
    tree = git(repo, "rev-parse", f"refs/heads/{branch}^{{tree}}").stdout.strip()
    squashed = git(repo, "commit-tree", tree, "-p", main, "-m", "A build of its own").stdout.strip()
    git(repo, "push", "-q", "--force", str(bare), f"{squashed}:refs/heads/{branch}")
    git(repo, "update-ref", f"refs/heads/{branch}", squashed)
    return squashed


async def _record_squashed(build_id, task_id, squashed):
    """The records that push left: the build's last pushed commit and the task's pushed landing
    name the squashed commit; its batch still names the merge chain it squashed."""
    async with async_session_factory() as db:
        build = await db.get(Build, build_id)
        build.pr_pushed_sha = squashed
        landing = await landing_queue.latest_landing(db, task_id)
        row = await db.get(TaskLanding, landing.id)
        row.landed_sha = squashed
        await db.commit()


# --- history-kept-after-push (FR-1) --------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_kept_after_push_a_task_holding_an_earlier_tasks_work_merges_cleanly(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    repo, bare, fake, build_id = await _build(
        app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch
    )
    tasks = await _tasks_by_key()
    branch = pull_requests.build_branch_name(build_id)
    a = await _work(repo, tasks["t1"], "alpha.py", "a = 1\n")
    await _approve(tasks["t1"])
    first = _remote(bare, f"refs/heads/{branch}")
    assert first is not None, (await _build_row(build_id)).pr_error
    assert _local(repo, branch) == first

    # B holds A's work and edits the very lines A edited.
    b = await _work_on_top_of(repo, tasks["t2"], a, "alpha.py", "a = 2\n")
    await _approve(tasks["t2"])

    assert await _status(tasks["t2"].id) == "approved", (await _latest(tasks["t2"].id)).reason
    assert (await _latest(tasks["t2"].id)).state == pull_requests.PUSHED
    tip = _remote(bare, f"refs/heads/{branch}")
    assert _is_ancestor(repo, first, tip), "A's pushed commit is an ancestor of the new tip"
    assert _is_ancestor(repo, b, tip)
    assert _local(repo, branch) == tip, "the local build branch equals the remote one"
    assert (await _build_row(build_id)).pr_pushed_sha == tip


# --- squashed-build-first-push (FR-1's exception) ------------------------------------------------


@pytest.mark.asyncio
async def test_squashed_build_first_push_replaces_the_squash_with_the_merge_chain(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    repo, bare, fake, build_id = await _build(
        app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch
    )
    tasks = await _tasks_by_key()
    branch = pull_requests.build_branch_name(build_id)
    main = git(repo, "rev-parse", "main").stdout.strip()
    a = await _work(repo, tasks["t1"], "alpha.py", "a = 1\n")
    await _approve(tasks["t1"])
    squashed = _squash_as_before(repo, bare, branch, main)
    await _record_squashed(build_id, tasks["t1"].id, squashed)

    b = await _work_on_top_of(repo, tasks["t2"], a, "alpha.py", "a = 2\n")
    await _approve(tasks["t2"])

    assert await _status(tasks["t2"].id) == "approved", (await _latest(tasks["t2"].id)).reason
    tip = _remote(bare, f"refs/heads/{branch}")
    assert tip != squashed
    assert not _is_ancestor(repo, squashed, tip), "the squashed commit is replaced"
    assert _is_ancestor(repo, a, tip) and _is_ancestor(repo, b, tip), "by the merge chain"
    assert _local(repo, branch) == tip


@pytest.mark.asyncio
async def test_squashed_build_first_push_is_refused_when_someone_else_moved_the_branch(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    repo, bare, fake, build_id = await _build(
        app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch
    )
    tasks = await _tasks_by_key()
    branch = pull_requests.build_branch_name(build_id)
    main = git(repo, "rev-parse", "main").stdout.strip()
    a = await _work(repo, tasks["t1"], "alpha.py", "a = 1\n")
    await _approve(tasks["t1"])
    squashed = _squash_as_before(repo, bare, branch, main)
    await _record_squashed(build_id, tasks["t1"].id, squashed)
    # Somebody else pushes on top of the squashed commit on GitHub.
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", "-b", branch, str(bare), str(other))
    git(other, "config", "user.email", "o@example.com")
    git(other, "config", "user.name", "Other")
    (other / "theirs.py").write_text("t = 1\n", encoding="utf-8")
    git(other, "add", "theirs.py")
    git(other, "commit", "-q", "-m", "their work")
    git(other, "push", "-q", "origin", branch)
    theirs = git(other, "rev-parse", "HEAD").stdout.strip()

    await _work_on_top_of(repo, tasks["t2"], a, "alpha.py", "a = 2\n")
    await _approve(tasks["t2"])

    assert _remote(bare, f"refs/heads/{branch}") == theirs, "nothing was replaced"
    landing = await _latest(tasks["t2"].id)
    assert landing.state == landing_queue.NOT_LANDED and "refused" in landing.reason
    assert _local(repo, branch) == squashed, "the local build branch did not move"


# --- setting-ignored-by-route (FR-2) -------------------------------------------------------------


@pytest.mark.asyncio
async def test_setting_ignored_by_route_and_the_push_carries_the_merge_chain(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    repo, bare, fake, build_id = await _build(
        app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch
    )
    saved = await app.put(SETTINGS, json={"pr_single_commit": True}, headers=auth_headers)
    assert saved.status_code == 200, saved.text
    assert "pr_single_commit" not in saved.json()
    read = await app.get(SETTINGS, headers=auth_headers)
    assert read.status_code == 200 and "pr_single_commit" not in read.json()

    tasks = await _tasks_by_key()
    branch = pull_requests.build_branch_name(build_id)
    one = await _work(repo, tasks["t1"], "alpha.py", "a = 1\n")
    await _approve(tasks["t1"])

    tip = _remote(bare, f"refs/heads/{branch}")
    assert tip is not None, (await _build_row(build_id)).pr_error
    assert _is_ancestor(repo, one, tip), "the task's own commit is in the pushed history"
    above = git(bare, "rev-list", f"refs/heads/main..{tip}").stdout.split()
    assert len(above) > 1, "not a single commit on main"


# --- send-back-names-build-branch, send-back-names-main (FR-3) -----------------------------------


@pytest.mark.asyncio
async def test_send_back_names_the_build_branch_and_lands_once_it_is_merged(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    repo, bare, fake, build_id = await _build(
        app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch
    )
    tasks = await _tasks_by_key()
    x = tasks["t2"]
    branch = pull_requests.build_branch_name(build_id)
    await _work(repo, tasks["t1"], "alpha.py", "a = 1\n")
    await _approve(tasks["t1"])
    # X, branched from main, edits what t1 pushed: a conflict with the build branch, not main.
    await _work(repo, x, "alpha.py", "a = 'x'\n")
    await _approve(x)

    assert await _status(x.id) == "revision_needed"
    reason_class, notes = await _merge_needed_reason(x.id)
    assert reason_class == "merge-needed"
    assert f"onto the build branch {branch}" in notes
    assert f"Merge {branch} into the task's branch" in notes
    assert "alpha.py" in notes
    assert "Merge main" not in notes
    assert (await _latest(x.id)).reason == notes

    # The builder merges the build branch in, resolves the conflict, and completes it again.
    task_branch = worktrees.task_branch_name(x.id)
    git(repo, "checkout", "-q", task_branch)
    git(repo, "merge", "-q", "--no-edit", branch)
    (repo / "alpha.py").write_text("a = 'x'\n", encoding="utf-8")
    git(repo, "add", "alpha.py")
    git(repo, "commit", "-q", "--no-edit")
    resolved = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    await _evidence(x.id, resolved, 1)
    await _move(x.id, "in_progress", "dev", run_id="run-t2-again-dev")
    await _approve(x, again=True)

    assert await _status(x.id) == "approved", (await _latest(x.id)).reason
    assert (await _latest(x.id)).state == pull_requests.PUSHED
    assert _is_ancestor(repo, resolved, _remote(bare, f"refs/heads/{branch}"))


@pytest.mark.asyncio
async def test_send_back_names_main_when_the_conflict_is_with_main(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    repo, bare, fake, build_id = await _build(
        app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch
    )
    tasks = await _tasks_by_key()
    branch = pull_requests.build_branch_name(build_id)
    await _work(repo, tasks["t1"], "alpha.py", "a = 1\n")
    await _approve(tasks["t1"])
    _push_to_main(tmp_path, bare, "beta.py", "b = 'main'\n")

    await _work(repo, tasks["t2"], "beta.py", "b = 'task'\n")
    await _approve(tasks["t2"])

    assert await _status(tasks["t2"].id) == "revision_needed"
    reason_class, notes = await _merge_needed_reason(tasks["t2"].id)
    assert reason_class == "merge-needed"
    assert "onto GitHub's main" in notes and "beta.py" in notes
    assert "Merge main from GitHub into the task's branch" in notes
    assert branch not in notes
