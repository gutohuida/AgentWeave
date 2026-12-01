"""A half-removed task checkout never refuses the task's turn
(`a-pull-request-build-lands-every-task-without-hand-repairs-and-says-truthfully-what-landed`,
FR-10, FR-11, D2, D6).

Before this every turn on such a task was refused with "Move or delete that directory", which a
folder another process holds open on Windows cannot satisfy. The worktree-level cases (matching,
differing, line endings, held open) are in `test_worktrees.py`; this one drives the trigger route,
because the sentence the task shows (D6) and the turn's working directory are decided there.

A real repository under `tmp_path` (the suite's default project workspace); only the runner
process is faked.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from hub import worktrees
from hub.db.engine import async_session_factory
from hub.db.models import Task

from .test_agent_trigger import _await_background_run, _fake_pty
from .test_loop_lands_its_work import loop_task, make_loop
from .test_task_integration import drive_to, git, make_repo, set_main_branch

_REAL_ENSURE_TASK_WORKTREE = worktrees.ensure_task_worktree

_RESULT = '{"type":"result","subtype":"success","is_error":false,"session_id":"s"}\n'


async def _builder(app, auth_headers, bind_runner):
    sync = await app.post(
        "/api/v1/projects/proj-test/session/sync",
        json={"data": {"agents": {"builder": {"runner": "claude"}}}},
        headers=auth_headers,
    )
    assert sync.status_code == 200, sync.text
    await bind_runner("builder", cli="claude")


async def _turn(app, auth_headers, task_id):
    """One turn on *task_id*. Returns the directory its process was started in."""
    inner = _fake_pty([_RESULT])
    calls = []

    def spawn(cmd, *args, **kwargs):
        calls.append(kwargs.get("cwd"))
        return inner(cmd, *args, **kwargs)

    with patch("hub.api.v1.agent_trigger.PtySession.spawn", spawn):  # noqa: SIM117
        with patch("hub.runner_adapters.base.shutil.which", return_value="/usr/bin/claude"):
            response = await app.post(
                "/api/v1/projects/proj-test/agent/trigger",
                json={"agent": "builder", "message": "carry on", "task_id": task_id},
                headers=auth_headers,
            )
            assert response.status_code == 200, response.text
            await _await_background_run()
    assert calls, "no turn was started"
    return calls[-1]


@pytest.mark.asyncio
async def test_a_differing_checkout_is_replaced_and_the_task_says_where_the_old_one_is(
    app, auth_headers, bind_runner, tmp_path, monkeypatch
):
    make_repo(tmp_path)
    await set_main_branch("main")
    await _builder(app, auth_headers, bind_runner)
    monkeypatch.setattr(worktrees, "ensure_task_worktree", _REAL_ENSURE_TASK_WORKTREE)
    loop = await make_loop(app, auth_headers, name="half-removed")
    task_id = await loop_task(app, auth_headers, loop, title="T")
    started = await drive_to(app, auth_headers, task_id, "assigned", "in_progress")
    assert started.status_code == 200, started.text
    worktrees.seed_repo_excludes(tmp_path)
    old = _REAL_ENSURE_TASK_WORKTREE(tmp_path, task_id, "main")
    (old / ".git").unlink()
    (old / "README.md").write_bytes(b"edited, never committed\n")
    before = {p.name: p.read_bytes() for p in old.iterdir()}

    cwd = await _turn(app, auth_headers, task_id)

    fresh = old.with_name(f"{task_id}-2")
    assert str(cwd) == str(fresh)
    assert {p.name: p.read_bytes() for p in old.iterdir()} == before
    assert git(fresh, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == (
        worktrees.task_branch_name(task_id)
    )
    async with async_session_factory() as session:
        task = await session.get(Task, task_id)
        notes = str(task.notes or "")
    assert f"Checkout {old} was left behind: 1 tracked file(s) differ from" in notes, notes
    assert f"A fresh checkout is at {fresh}; the old folder was not changed." in notes, notes

    # The next turn runs in the replacement and adds nothing more to the notes.
    assert str(await _turn(app, auth_headers, task_id)) == str(fresh)
    async with async_session_factory() as session:
        assert str((await session.get(Task, task_id)).notes or "") == notes
