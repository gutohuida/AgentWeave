"""A half-removed task checkout never refuses the task's turn
(`a-pull-request-build-lands-every-task-without-hand-repairs-and-says-truthfully-what-landed`,
FR-10, FR-11, D2, D6).

Before this every turn on such a task was refused with "Move or delete that directory", which a
folder another process holds open on Windows cannot satisfy. The worktree-level cases (matching,
differing, line endings, held open) are in `test_worktrees.py`; these drive the trigger route,
because the sentence the task shows (D6), the turn's working directory and whether its
conversation is resumed are decided there -- including when the turn that made the replacement
is held and rolled back (QA's send-back of PRBLE-5).

A real repository under `tmp_path` (the suite's default project workspace); only the runner
process is faked.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from hub import runner_config_guard, worktrees
from hub.api.v1 import agent_trigger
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
    """One turn on *task_id*. Returns `(cwd, argv)` of the process it started, or `(None, None)`
    when none was started (the turn was held)."""
    inner = _fake_pty([_RESULT])
    calls = []

    def spawn(cmd, *args, **kwargs):
        calls.append((kwargs.get("cwd"), list(cmd)))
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
    await agent_trigger.settle_replaced_checkout_notes()
    return calls[-1] if calls else (None, None)


async def _notes(task_id) -> str:
    async with async_session_factory() as session:
        return str((await session.get(Task, task_id)).notes or "")


async def _task_whose_checkout_was_half_removed(app, auth_headers, bind_runner, tmp_path, mp):
    """A task with one turn run in its checkout (so its conversation has a session that ran
    there), whose checkout then lost its `.git` link and had a tracked file edited.
    Returns `(task id, old folder, its files)`."""
    make_repo(tmp_path)
    await set_main_branch("main")
    await _builder(app, auth_headers, bind_runner)
    mp.setattr(worktrees, "ensure_task_worktree", _REAL_ENSURE_TASK_WORKTREE)
    loop = await make_loop(app, auth_headers, name="half-removed")
    task_id = await loop_task(app, auth_headers, loop, title="T")
    started = await drive_to(app, auth_headers, task_id, "assigned", "in_progress")
    assert started.status_code == 200, started.text
    old = worktrees.task_worktree_path(tmp_path, task_id)
    cwd, _ = await _turn(app, auth_headers, task_id)
    assert str(cwd) == str(old)
    (old / ".git").unlink()
    (old / "README.md").write_bytes(b"edited, never committed\n")
    return task_id, old, _files(old)


def _files(folder):
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


def _expected(old, fresh, task_id):
    return (
        f"Checkout {old} was left behind: 1 tracked file(s) differ from "
        f"{worktrees.task_branch_name(task_id)}. A fresh checkout is at {fresh}; "
        "the old folder was not changed."
    )


@pytest.mark.asyncio
async def test_a_differing_checkout_is_replaced_and_the_task_says_where_the_old_one_is(
    app, auth_headers, bind_runner, tmp_path, monkeypatch
):
    task_id, old, before = await _task_whose_checkout_was_half_removed(
        app, auth_headers, bind_runner, tmp_path, monkeypatch
    )

    cwd, argv = await _turn(app, auth_headers, task_id)

    fresh = old.with_name(f"{task_id}-2")
    assert str(cwd) == str(fresh)
    assert "--resume" not in argv, "the session that ran in the old folder was resumed"
    assert _files(old) == before
    assert git(fresh, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == (
        worktrees.task_branch_name(task_id)
    )
    notes = await _notes(task_id)
    assert _expected(old, fresh, task_id) in notes, notes

    # The next turn runs in the replacement, resumes the session that ran there, and adds
    # nothing more to the notes.
    cwd, argv = await _turn(app, auth_headers, task_id)
    assert str(cwd) == str(fresh)
    assert "--resume" in argv
    assert await _notes(task_id) == notes


@pytest.mark.asyncio
async def test_the_note_survives_a_first_turn_that_was_held(
    app, auth_headers, bind_runner, tmp_path, monkeypatch
):
    """QA's reproduction: the turn that made the replacement is held after provisioning and
    rolled back. The note is still on the task, the next turn runs in the replacement, and that
    turn does not resume the conversation that ran in the old folder."""
    task_id, old, before = await _task_whose_checkout_was_half_removed(
        app, auth_headers, bind_runner, tmp_path, monkeypatch
    )
    real_hold = runner_config_guard.hold_if_changed
    held = []

    async def hold_once(session, **kwargs):
        if not held:
            held.append(kwargs["workspace_dir"])

            async def open_nothing(_session):
                return None

            return runner_config_guard.RunnerConfigHold("held by the test", open_nothing)
        return await real_hold(session, **kwargs)

    monkeypatch.setattr(runner_config_guard, "hold_if_changed", hold_once)

    cwd, _ = await _turn(app, auth_headers, task_id)

    fresh = old.with_name(f"{task_id}-2")
    assert cwd is None and held == [str(fresh)], "the first turn was not held at the replacement"
    notes = await _notes(task_id)
    assert _expected(old, fresh, task_id) in notes, notes

    cwd, argv = await _turn(app, auth_headers, task_id)

    assert str(cwd) == str(fresh)
    assert "--resume" not in argv, "the session that ran in the old folder was resumed"
    assert await _notes(task_id) == notes
    assert _files(old) == before


@pytest.mark.asyncio
async def test_a_note_lost_before_it_was_written_is_written_by_the_next_turn(
    app, auth_headers, bind_runner, tmp_path, monkeypatch
):
    """The backstop: a note whose write never happened (the Hub stopped first) is derived again
    from the old folder beside the registered replacement, once."""
    task_id, old, _ = await _task_whose_checkout_was_half_removed(
        app, auth_headers, bind_runner, tmp_path, monkeypatch
    )
    with patch.object(agent_trigger, "_note_replaced_checkout"):
        cwd, _ = await _turn(app, auth_headers, task_id)
    fresh = old.with_name(f"{task_id}-2")
    assert str(cwd) == str(fresh)
    assert await _notes(task_id) == ""

    cwd, _ = await _turn(app, auth_headers, task_id)

    assert str(cwd) == str(fresh)
    notes = await _notes(task_id)
    assert _expected(old, fresh, task_id) in notes, notes
    await _turn(app, auth_headers, task_id)
    assert await _notes(task_id) == notes
