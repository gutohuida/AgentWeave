"""Direct landings push before they land (`local-and-github-main-stay-in-sync`, task
`landing-push`): FR-1, FR-2, FR-3 and FR-4.

Real git and real check processes throughout, against a local bare repository standing in for the
remote; a second clone of it stands in for anything that moves the remote's main from elsewhere (a
pull request merged on the host). The batch is built on the remote's main as a sync fetched it,
pushed with a lease before the local main moves, built and checked again when the lease refuses it,
and left `awaiting_push` -- its task approved, sent back to nobody -- when the push cannot happen.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sqlalchemy import select

from hub import landing_queue, main_sync
from hub.db.engine import async_session_factory
from hub.db.models import LandingBatch, Project, Task, TaskTransition

from .test_approved_work_merges_in_batches import (
    approve,
    batches,
    counting_check,
    landings_of,
    runs_in,
    set_checks,
    tasks_under_review,
)
from .test_main_sync import NetworkCalls, _timed_tick
from .test_task_integration import git

PROJECT = "/api/v1/projects/proj-test"


@pytest.fixture(autouse=True)
def _window(monkeypatch):
    monkeypatch.setattr(landing_queue, "BATCH_GATHER_SECONDS", 3600.0)
    yield
    landing_queue.cancel_timers()


def _tip(repo: Path, ref: str = "main") -> str:
    return git(repo, "rev-parse", ref).stdout.strip()


def _remote_main(bare: Path) -> str:
    return git(bare, "rev-parse", "refs/heads/main").stdout.strip()


def _contains(repo: Path, ancestor: str, descendant: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


async def _synced_project(tmp_path, tmp_path_factory, count, *, files=None, hook=None):
    """*count* tasks under review in proj-test, whose repository has a bare `origin` holding the
    same main, the main sync on, and one counting check. *hook*: a pre-receive hook's body."""
    ids, works = await tasks_under_review(tmp_path, count, files=files)
    bare = tmp_path_factory.mktemp("remote") / "remote.git"
    git(bare.parent, "init", "-q", "--bare", str(bare))
    git(tmp_path, "remote", "add", "origin", str(bare))
    git(tmp_path, "push", "-q", "origin", "main")
    if hook is not None:
        script = bare / "hooks" / "pre-receive"
        script.write_text("#!/bin/sh\n" + hook, encoding="utf-8", newline="\n")
        script.chmod(0o755)
    async with async_session_factory() as session:
        (await session.get(Project, "proj-test")).main_sync = True
        await session.commit()
    check, counter = counting_check(tmp_path_factory)
    await set_checks([check])
    return ids, works, bare, counter


def _push_from_elsewhere(tmp_path_factory, bare: Path, name: str, content: str) -> str:
    """A commit on the remote's main made in another clone: a pull request merged on the host."""
    other = tmp_path_factory.mktemp("other") / "clone"
    git(other.parent, "clone", "-q", "-b", "main", str(bare), str(other))
    git(other, "config", "user.email", "elsewhere@example.com")
    git(other, "config", "user.name", "elsewhere")
    (other / name).write_text(content, encoding="utf-8")
    git(other, "add", name)
    git(other, "commit", "-q", "-m", f"elsewhere: {name}")
    pushed = git(other, "push", "-q", "origin", "main")
    assert pushed.returncode == 0, pushed.stderr
    return _tip(other)


async def _approve_all(app, auth_headers, ids) -> None:
    for task_id in ids:
        response = await approve(app, auth_headers, task_id)
        assert response.status_code == 200, response.text


async def _status(task_id: str) -> str:
    async with async_session_factory() as session:
        return (await session.get(Task, task_id)).status


async def _sent_back(task_ids) -> list:
    async with async_session_factory() as session:
        return list(
            (
                await session.execute(
                    select(TaskTransition.task_id).where(
                        TaskTransition.task_id.in_(list(task_ids)),
                        TaskTransition.to_status == "revision_needed",
                    )
                )
            ).scalars()
        )


def _after_checks(monkeypatch, then, *, times=1):
    """Run *then* right after each of the first *times* batch check runs: the window between a
    batch's checks and its push."""
    real = landing_queue.run_batch_checks
    calls = {"n": 0}

    async def checked(*args, **kwargs):
        outcome = await real(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] <= times:
            then(calls["n"])
        return outcome

    monkeypatch.setattr(landing_queue, "run_batch_checks", checked)
    return calls


# --- FR-1: the batch is built on the remote's main as fetched -----------------------------------


@pytest.mark.asyncio
async def test_batch_built_on_fetched_remote(app, auth_headers, tmp_path, tmp_path_factory):
    ids, works, bare, _counter = await _synced_project(tmp_path, tmp_path_factory, 1)
    outside = _push_from_elsewhere(tmp_path_factory, bare, "merged_pr.py", "pr = 1\n")
    assert not _contains(tmp_path, outside, "main"), "the local main already held it"

    await _approve_all(app, auth_headers, ids)
    await landing_queue.drain()

    (batch,) = [b for b in await batches() if b.state == "landed"]
    assert batch.base_sha == outside, "the batch was not built on the remote's main as fetched"
    landed = (await landings_of(ids[0]))[-1]
    assert landed.state == "landed"
    assert _contains(tmp_path, outside, landed.landed_sha)
    assert _contains(tmp_path, works[0], landed.landed_sha)
    assert _remote_main(bare) == _tip(tmp_path) == landed.landed_sha


# --- FR-2: landed only once the remote holds it --------------------------------------------------


@pytest.mark.asyncio
async def test_landed_only_after_push(app, auth_headers, tmp_path, tmp_path_factory, monkeypatch):
    ids, works, bare, counter = await _synced_project(tmp_path, tmp_path_factory, 2)
    before = _tip(tmp_path)
    seen = {}
    real_record = landing_queue._record_landed

    async def recorded(root, main_branch, batch_id, base, prefixes, landings):
        # The moment the Hub records the landing, the remote already holds the checked commit and
        # the local main equals it.
        seen["remote"], seen["local"], seen["checked"] = (
            _remote_main(bare),
            _tip(tmp_path),
            prefixes[-1],
        )
        return await real_record(root, main_branch, batch_id, base, prefixes, landings)

    monkeypatch.setattr(landing_queue, "_record_landed", recorded)
    await _approve_all(app, auth_headers, ids)
    await landing_queue.drain()

    assert seen["remote"] == seen["local"] == seen["checked"]
    (batch,) = await batches()
    assert batch.state == "landed" and batch.merged_sha == seen["checked"]
    assert len(runs_in(counter)) == 1
    assert git(tmp_path, "rev-parse", f"{seen['checked']}^{{tree}}").stdout.strip() in runs_in(
        counter
    ), "what was pushed is not what was checked"
    assert _remote_main(bare) == _tip(tmp_path) == seen["checked"]
    assert all(_contains(tmp_path, work, "main") for work in works)
    assert _contains(tmp_path, before, "main")


@pytest.mark.asyncio
async def test_a_failed_push_records_nothing_landed_and_leaves_main(
    app, auth_headers, tmp_path, tmp_path_factory, monkeypatch
):
    ids, works, bare, _counter = await _synced_project(tmp_path, tmp_path_factory, 1)
    before_local, before_remote = _tip(tmp_path), _remote_main(bare)

    def failing_push(root, remote, branch, sha, expected):
        return subprocess.CompletedProcess(
            ["git", "push"], 128, "", "fatal: unable to access 'x': Could not resolve host: x"
        )

    monkeypatch.setattr(main_sync, "_push", failing_push)
    await _approve_all(app, auth_headers, ids)
    await landing_queue.drain()

    landing = (await landings_of(ids[0]))[-1]
    assert landing.state == landing_queue.AWAITING_PUSH
    assert landing.landed_sha is None
    assert _tip(tmp_path) == before_local, "the local main moved although the push failed"
    assert _remote_main(bare) == before_remote
    assert not any(b.state == "landed" for b in await batches())
    assert await _status(ids[0]) == "approved"


# --- FR-3: a lease refusal builds the batch again on the new tip ---------------------------------


@pytest.mark.asyncio
async def test_lease_refusal_rebuilds(app, auth_headers, tmp_path, tmp_path_factory, monkeypatch):
    ids, works, bare, counter = await _synced_project(tmp_path, tmp_path_factory, 2)
    a = _tip(tmp_path)
    moved = {}
    _after_checks(
        monkeypatch,
        lambda _n: moved.setdefault(
            "b", _push_from_elsewhere(tmp_path_factory, bare, "merged_pr.py", "pr = 1\n")
        ),
    )
    await _approve_all(app, auth_headers, ids)
    await landing_queue.drain()

    b = moved["b"]
    rows = await batches()
    assert [row.state for row in rows] == ["superseded", "landed"], [
        (row.state, row.error) for row in rows
    ]
    assert rows[0].base_sha == a and rows[0].error.startswith(landing_queue.LEASE_REFUSED)
    assert rows[1].base_sha == b, "the batch was not built again on the remote's new tip"
    assert len(runs_in(counter)) == 2, "its checks did not run again on the new base"
    remote = _remote_main(bare)
    assert _contains(tmp_path, b, remote), "the remote's history lost the commit it moved to"
    assert remote == _tip(tmp_path) == rows[1].merged_sha
    assert all(_contains(tmp_path, work, remote) for work in works)
    assert await _sent_back(ids) == []
    assert [await _status(task_id) for task_id in ids] == ["approved", "approved"]


@pytest.mark.asyncio
async def test_rebuild_conflict_sends_back_only_the_conflicting_task(
    app, auth_headers, tmp_path, tmp_path_factory, monkeypatch
):
    files = {1: ("shared.py", "mine = 1\n"), 2: ("feature_2.py", "x = 2\n")}
    ids, works, bare, counter = await _synced_project(tmp_path, tmp_path_factory, 2, files=files)
    _after_checks(
        monkeypatch,
        lambda _n: _push_from_elsewhere(tmp_path_factory, bare, "shared.py", "theirs = 1\n"),
    )
    await _approve_all(app, auth_headers, ids)
    await landing_queue.drain()

    assert await _sent_back(ids) == [ids[0]]
    assert await _status(ids[0]) == "revision_needed"
    assert (await landings_of(ids[0]))[-1].state == landing_queue.SENT_BACK
    other = (await landings_of(ids[1]))[-1]
    assert other.state == "landed"
    remote = _remote_main(bare)
    assert _contains(tmp_path, works[1], remote) and not _contains(tmp_path, works[0], remote)
    assert remote == _tip(tmp_path)


@pytest.mark.asyncio
async def test_a_remote_that_keeps_moving_waits_for_the_timed_sync(
    app, auth_headers, tmp_path, tmp_path_factory, monkeypatch
):
    ids, works, bare, counter = await _synced_project(tmp_path, tmp_path_factory, 1)
    _after_checks(
        monkeypatch,
        lambda n: _push_from_elsewhere(tmp_path_factory, bare, f"pr_{n}.py", f"pr = {n}\n"),
        times=main_sync.LEASE_ATTEMPTS,
    )
    await _approve_all(app, auth_headers, ids)
    await landing_queue.drain()

    # Three lease refusals in a row: it waits, and does not loop its checks.
    assert len(runs_in(counter)) == main_sync.LEASE_ATTEMPTS
    landing = (await landings_of(ids[0]))[-1]
    assert landing.state == landing_queue.AWAITING_PUSH
    assert landing.reason.startswith(landing_queue.REMOTE_KEEPS_MOVING)
    assert await _status(ids[0]) == "approved" and await _sent_back(ids) == []

    # The next timed sync builds it again; the remote has stopped moving, so it lands.
    await _timed_tick()
    await landing_queue.drain()
    assert len(runs_in(counter)) == main_sync.LEASE_ATTEMPTS + 1
    landing = (await landings_of(ids[0]))[-1]
    assert landing.state == "landed"
    assert _remote_main(bare) == _tip(tmp_path) == landing.landed_sha


# --- FR-4: a push that cannot happen waits ------------------------------------------------------


@pytest.mark.asyncio
async def test_unreachable_remote_waits(app, auth_headers, tmp_path, tmp_path_factory, monkeypatch):
    ids, works, bare, counter = await _synced_project(tmp_path, tmp_path_factory, 1)
    missing = tmp_path_factory.mktemp("gone") / "nowhere.git"
    _after_checks(
        monkeypatch, lambda _n: git(tmp_path, "remote", "set-url", "origin", str(missing))
    )
    before = _tip(tmp_path)
    await _approve_all(app, auth_headers, ids)
    await landing_queue.drain()

    landing = (await landings_of(ids[0]))[-1]
    assert landing.state == landing_queue.AWAITING_PUSH
    assert landing.reason.startswith("unreachable"), landing.reason
    assert await _status(ids[0]) == "approved" and await _sent_back(ids) == []
    assert _tip(tmp_path) == before
    # The build shows it: its task's landing state and reason, as the Running tab reads them.
    async with async_session_factory() as session:
        shown = await landing_queue.landing_states(session, Task.id == ids[0])
    assert shown[ids[0]][0] == landing_queue.AWAITING_PUSH
    assert shown[ids[0]][1].startswith("unreachable")
    # The project shows it: its main sync state.
    sync = (await app.get(f"{PROJECT}/main/sync", headers=auth_headers)).json()["sync"]
    assert sync["state"] == "unreachable" and "nowhere.git" in sync["reason"], sync

    # A timed sync while still unreachable: still waiting, nothing sent back.
    await _timed_tick()
    await landing_queue.drain()
    assert (await landings_of(ids[0]))[-1].state == landing_queue.AWAITING_PUSH

    # Reachable again: the next timed sync pushes it, with no operator action and no new check.
    git(tmp_path, "remote", "set-url", "origin", str(bare))
    await _timed_tick()
    await landing_queue.drain()
    landing = (await landings_of(ids[0]))[-1]
    assert landing.state == "landed"
    assert _remote_main(bare) == _tip(tmp_path) == landing.landed_sha
    assert _contains(tmp_path, works[0], landing.landed_sha)
    assert len(runs_in(counter)) == 1
    assert await _sent_back(ids) == []


@pytest.mark.asyncio
async def test_hook_rejection_waits_without_retry(
    app, auth_headers, tmp_path, tmp_path_factory, monkeypatch
):
    ids, works, bare, counter = await _synced_project(
        tmp_path,
        tmp_path_factory,
        1,
        hook='echo "denied by the server policy" >&2\nexit 1\n',
    )
    before = _tip(tmp_path)
    network = NetworkCalls(monkeypatch)
    await _approve_all(app, auth_headers, ids)
    await landing_queue.drain()
    await _timed_tick()
    await landing_queue.drain()
    await _timed_tick()
    await landing_queue.drain()

    pushes = [call for call in network.calls if "push" in call[1:3]]
    assert len(pushes) == 1, pushes
    landing = (await landings_of(ids[0]))[-1]
    assert landing.state == landing_queue.AWAITING_PUSH
    assert landing.reason.startswith("rejected"), landing.reason
    assert "denied by the server policy" in landing.reason
    async with async_session_factory() as session:
        batch = (
            await session.execute(select(LandingBatch).where(LandingBatch.id == landing.batch_id))
        ).scalar_one()
    assert batch.state == landing_queue.AWAITING_PUSH
    assert await _status(ids[0]) == "approved" and await _sent_back(ids) == []
    assert _tip(tmp_path) == before

    # Sync now tries it again whatever its reason (D6): with the hook gone, it lands.
    (bare / "hooks" / "pre-receive").unlink()
    response = await app.post(f"{PROJECT}/main/sync", headers=auth_headers)
    assert response.status_code == 200, response.text
    await landing_queue.drain()
    landing = (await landings_of(ids[0]))[-1]
    assert landing.state == "landed"
    assert _remote_main(bare) == _tip(tmp_path) == landing.landed_sha
    assert len(runs_in(counter)) == 1
