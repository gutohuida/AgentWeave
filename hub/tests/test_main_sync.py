"""The local main and the remote's main stay in sync (`local-and-github-main-stay-in-sync`), task
`sync-core`: FR-6, FR-7, FR-8, FR-9 and FR-12.

Real git throughout, against a local bare repository standing in for the remote. A second clone of
that bare repository stands in for anything that moves the remote's main from elsewhere (a pull
request merged on the host, a push from another machine). The sync runs the three ways it is
reached: before a task's checkout is created (a real turn, stopped at its spawn), on the main
watch's timed look, and through `POST /main/sync` (Sync now).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import func, select

from hub import main_sync, main_watch, pr_hosts, project_checks, traces, worktrees
from hub.db.engine import async_session_factory
from hub.db.models import Project, TaskCheckRun

from .test_task_integration import git
from .test_turn_workspace import (
    BOUND_TASK,
    _agent,
    _conversation,
    _init_repo,
    _real_worktrees,
    _task,
    _turn,
)

PROJECT = "/api/v1/projects/proj-test"


async def _set(**fields) -> None:
    async with async_session_factory() as session:
        project = await session.get(Project, "proj-test")
        for name, value in fields.items():
            setattr(project, name, value)
        await session.commit()


def _tip(repo: Path, ref: str = "main") -> str:
    return git(repo, "rev-parse", ref).stdout.strip()


def _remote(bare: Path) -> str:
    found = git(bare, "rev-parse", "--verify", "--quiet", "refs/heads/main")
    return found.stdout.strip() if found.returncode == 0 else ""


def _commit(repo: Path, name: str, content: str, message: str) -> str:
    (repo / name).write_text(content, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", message)
    return _tip(repo, "HEAD")


async def _project(tmp_path: Path, bind, *, remote: bool = True, sync: bool = True):
    """proj-test bound to a repository on `main`, with the bare repository as `origin` holding the
    same main where *remote*, and the main sync setting *sync*."""
    repo = _init_repo(tmp_path / "repo")
    bare = tmp_path / "remote.git"
    if remote:
        git(tmp_path, "init", "-q", "--bare", str(bare))
        git(repo, "remote", "add", "origin", str(bare))
        git(repo, "push", "-q", "origin", "main")
    await bind(repo)
    await _set(main_branch="main", main_sync=sync)
    return repo, bare


def _push_from_elsewhere(tmp_path: Path, bare: Path, name: str, content: str) -> str:
    """A commit on the remote's main made in another clone: a PR merged on the host, say."""
    other = tmp_path / "other"
    if not other.exists():
        git(tmp_path, "clone", "-q", "-b", "main", str(bare), str(other))
        git(other, "config", "user.email", "elsewhere@example.com")
        git(other, "config", "user.name", "elsewhere")
    else:
        git(other, "pull", "-q", "--ff-only", "origin", "main")
    sha = _commit(other, name, content, f"elsewhere: {name}")
    git(other, "push", "-q", "origin", "main")
    return sha


async def _timed_tick() -> int:
    """One timed sync: the main watch's look that is its `TIMED_EVERY`th."""
    main_watch.forget()
    main_watch._looks = main_sync.TIMED_EVERY - 1
    await project_checks.watch_main_once()
    await main_sync.settle()
    return main_watch._looks


async def _start_a_task(app, auth_headers, bind_runner, monkeypatch, seen: dict) -> Path:
    """A real turn on a new task, stopped at its spawn; *seen* records the remote's main and the
    local main at the moment the checkout is made."""
    _real_worktrees(monkeypatch)
    real = worktrees.ensure_task_worktree

    def watched(repo_root, task_id, *args, **kwargs):
        bare = seen.get("bare")
        seen["remote_at_checkout"] = _remote(bare) if bare else None
        seen["local_at_checkout"] = _tip(Path(repo_root))
        return real(repo_root, task_id, *args, **kwargs)

    monkeypatch.setattr(worktrees, "ensure_task_worktree", watched)
    await _agent(app, auth_headers, bind_runner, "writer")
    conversation_id = await _conversation("writer")
    await _task(BOUND_TASK)
    cwd = await _turn(
        async_session_factory,
        project_id="proj-test",
        agent="writer",
        message="work on it",
        conversation_id=conversation_id,
        task_id=BOUND_TASK,
    )
    await main_sync.settle()
    assert cwd is not None
    return Path(cwd)


class NetworkCalls:
    """Every git command that reaches a remote, wherever in the Hub it is made."""

    VERBS = frozenset({"fetch", "push", "pull", "ls-remote", "clone"})

    def __init__(self, monkeypatch) -> None:
        self.calls: list = []
        real = traces.run

        def counted(args, *rest, **kwargs):
            argv = [str(a) for a in args]
            if argv and Path(argv[0]).stem == "git" and self.VERBS & set(argv[1:3]):
                self.calls.append(argv)
            return real(args, *rest, **kwargs)

        monkeypatch.setattr(traces, "run", counted)


# --- FR-6: the operator's commits are pushed ----------------------------------------------------


@pytest.mark.asyncio
async def test_operator_commit_pushed_before_next_task(
    app, auth_headers, bind_runner, bind_project_workspace, tmp_path, monkeypatch
):
    repo, bare = await _project(tmp_path, bind_project_workspace)
    mine = _commit(repo, "operator.py", "x = 1\n", "the operator's own commit")
    assert _remote(bare) != mine

    seen: dict = {"bare": bare}
    checkout = await _start_a_task(app, auth_headers, bind_runner, monkeypatch, seen)

    # The remote held the commit before the checkout existed, and the checkout contains it.
    assert seen["remote_at_checkout"] == mine
    assert checkout == worktrees.task_worktree_path(repo, BOUND_TASK)
    assert (checkout / "operator.py").read_text(encoding="utf-8") == "x = 1\n"
    assert git(checkout, "merge-base", "--is-ancestor", mine, "HEAD").returncode == 0
    shown = (await app.get(f"{PROJECT}/main/sync", headers=auth_headers)).json()["sync"]
    assert shown["state"] == "equal" and shown["local"] == shown["remote_tip"] == mine


@pytest.mark.asyncio
async def test_operator_commit_pushed_on_timer(app, auth_headers, bind_project_workspace, tmp_path):
    repo, bare = await _project(tmp_path, bind_project_workspace)
    mine = _commit(repo, "operator.py", "x = 1\n", "the operator's own commit")

    # Nine looks with no move are not a timed sync ...
    main_watch.forget()
    await project_checks.watch_main_once()  # the first look records the tip
    for _ in range(main_sync.TIMED_EVERY - 2):
        await project_checks.watch_main_once()
    assert _remote(bare) != mine
    # ... and the tenth is.
    await project_checks.watch_main_once()
    assert main_watch._looks == main_sync.TIMED_EVERY
    assert _remote(bare) == mine
    assert _tip(repo) == mine
    shown = (await app.get(f"{PROJECT}/main/sync", headers=auth_headers)).json()["sync"]
    assert shown["state"] == "equal" and shown["last_synced_at"]


# --- FR-7: both moved ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_both_moved_clean_merge_pushed(app, auth_headers, bind_project_workspace, tmp_path):
    repo, bare = await _project(tmp_path, bind_project_workspace)
    theirs = _push_from_elsewhere(tmp_path, bare, "theirs.py", "t = 1\n")
    mine = _commit(repo, "mine.py", "m = 1\n", "the operator's own commit")

    await _timed_tick()

    merged = _tip(repo)
    assert git(repo, "rev-list", "--parents", "-n", "1", merged).stdout.split()[1:] == [
        mine,
        theirs,
    ]
    assert _remote(bare) == merged
    assert (repo / "theirs.py").is_file() and (repo / "mine.py").is_file()
    async with async_session_factory() as db:
        ran = (await db.execute(select(func.count()).select_from(TaskCheckRun))).scalar_one()
    assert ran == 0, "no check runs on the merge of the operator's commits"
    shown = (await app.get(f"{PROJECT}/main/sync", headers=auth_headers)).json()["sync"]
    assert (shown["state"], shown["local_only"], shown["remote_only"]) == ("equal", 0, 0)


@pytest.mark.asyncio
async def test_both_moved_conflict_shown(app, auth_headers, bind_project_workspace, tmp_path):
    repo, bare = await _project(tmp_path, bind_project_workspace)
    theirs = _push_from_elsewhere(tmp_path, bare, "README.md", "theirs\n")
    mine = _commit(repo, "README.md", "mine\n", "the operator's own edit")

    synced = await app.post(f"{PROJECT}/main/sync", headers=auth_headers)
    assert synced.status_code == 200, synced.text

    # Neither main moved ...
    assert _tip(repo) == mine and _remote(bare) == theirs
    # ... and the project's main state reports the split, naming the file.
    shown = (await app.get(f"{PROJECT}/main/sync", headers=auth_headers)).json()["sync"]
    assert shown["state"] == "split"
    assert shown["conflicting_files"] == ["README.md"]
    assert (shown["local_only"], shown["remote_only"]) == (1, 1)
    assert "README.md" in shown["reason"]
    # The body carries no host-named key, and the old names answer 404.
    assert "github" not in shown
    assert (await app.get(f"{PROJECT}/main/github", headers=auth_headers)).status_code == 404
    assert (await app.post(f"{PROJECT}/main/update", headers=auth_headers)).status_code == 404
    # A later look on the same tips keeps the verdict.
    await _timed_tick()
    again = (await app.get(f"{PROJECT}/main/sync", headers=auth_headers)).json()["sync"]
    assert again["state"] == "split" and _tip(repo) == mine and _remote(bare) == theirs


# --- FR-8: the remote's moves reach the local main ----------------------------------------------


@pytest.mark.asyncio
async def test_remote_move_reaches_local_on_timer(
    app, auth_headers, bind_project_workspace, tmp_path
):
    repo, bare = await _project(tmp_path, bind_project_workspace)
    theirs = _push_from_elsewhere(tmp_path, bare, "theirs.py", "t = 1\n")
    assert _tip(repo) != theirs

    await _timed_tick()

    assert _tip(repo) == theirs == _remote(bare)
    assert (repo / "theirs.py").is_file()
    # The sync's own move raises no notice (D3).
    notices = (await app.get(f"{PROJECT}/main-notices", headers=auth_headers)).json()["notices"]
    await project_checks.watch_main_once()
    assert (await app.get(f"{PROJECT}/main-notices", headers=auth_headers)).json()[
        "notices"
    ] == notices


@pytest.mark.asyncio
async def test_remote_move_reaches_local_before_a_task_starts(
    app, auth_headers, bind_runner, bind_project_workspace, tmp_path, monkeypatch
):
    repo, bare = await _project(tmp_path, bind_project_workspace)
    theirs = _push_from_elsewhere(tmp_path, bare, "theirs.py", "t = 1\n")

    seen: dict = {"bare": bare}
    checkout = await _start_a_task(app, auth_headers, bind_runner, monkeypatch, seen)

    assert seen["local_at_checkout"] == theirs
    assert _tip(repo) == theirs
    assert (checkout / "theirs.py").is_file()


# --- FR-9: a checkout holding changes is never touched ------------------------------------------


@pytest.mark.asyncio
async def test_dirty_checkout_not_moved(app, auth_headers, bind_project_workspace, tmp_path):
    repo, bare = await _project(tmp_path, bind_project_workspace)
    before = _tip(repo)
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    theirs = _push_from_elsewhere(tmp_path, bare, "README.md", "theirs\n")
    (repo / "README.md").write_text("the operator's uncommitted edit\n", encoding="utf-8")

    synced = (await app.post(f"{PROJECT}/main/sync", headers=auth_headers)).json()["sync"]
    await _timed_tick()

    assert (repo / "README.md").read_text(encoding="utf-8") == "the operator's uncommitted edit\n"
    assert not (repo / "theirs.py").exists()
    assert _tip(repo) == before
    shown = (await app.get(f"{PROJECT}/main/sync", headers=auth_headers)).json()["sync"]
    for body in (synced, shown):
        assert body["state"] == "behind" and body["remote_tip"] == theirs
        assert "uncommitted" in body["reason"]
    assert shown["behind"] is True and shown["can_update"] is False


# --- FR-12: no remote, or the sync off, is as before ---------------------------------------------


@pytest.mark.asyncio
async def test_no_remote_no_sync(
    app, auth_headers, bind_runner, bind_project_workspace, tmp_path, monkeypatch
):
    net = NetworkCalls(monkeypatch)
    repo, _bare = await _project(tmp_path, bind_project_workspace, remote=False, sync=True)
    mine = _commit(repo, "operator.py", "x = 1\n", "the operator's own commit")

    checkout = await _start_a_task(app, auth_headers, bind_runner, monkeypatch, {})
    await _timed_tick()
    shown = await app.get(f"{PROJECT}/main/sync", headers=auth_headers)
    now = await app.post(f"{PROJECT}/main/sync", headers=auth_headers)

    assert (checkout / "operator.py").is_file() and _tip(repo) == mine
    assert shown.json() == {"sync": None} and now.json() == {"sync": None}
    assert net.calls == []
    async with async_session_factory() as db:
        from hub.db.models import MainSyncState

        assert await db.get(MainSyncState, "proj-test") is None


@pytest.mark.asyncio
async def test_sync_default_follows_pr_landing(
    app, auth_headers, bind_runner, bind_project_workspace, tmp_path, monkeypatch
):
    """A project with a remote and PR landing off (so, after the migration, the sync off): the
    operator's commit and a task starting make no fetch or push and show no sync state. Turning PR
    landing on turns the sync on, and it pushes; once the operator has set the sync themselves,
    turning PR landing on again leaves it as they set it."""
    net = NetworkCalls(monkeypatch)
    repo, bare = await _project(tmp_path, bind_project_workspace, sync=False)
    before = _remote(bare)
    mine = _commit(repo, "operator.py", "x = 1\n", "the operator's own commit")

    await _start_a_task(app, auth_headers, bind_runner, monkeypatch, {"bare": bare})
    await _timed_tick()
    assert net.calls == [] and _remote(bare) == before
    assert (await app.get(f"{PROJECT}/main/sync", headers=auth_headers)).json() == {"sync": None}

    monkeypatch.setattr(pr_hosts, "readiness", lambda root, setting="auto": None)

    async def save(**body):
        saved = await app.put(f"{PROJECT}/settings", json=body, headers=auth_headers)
        assert saved.status_code == 200, saved.text
        return saved.json()

    assert (await save(pr_landing=True))["main_sync"] is True
    await _timed_tick()
    assert _remote(bare) == mine and net.calls

    # The operator turns the sync off themselves; PR landing off and on again does not undo that.
    assert (await save(main_sync=False))["main_sync"] is False
    await save(pr_landing=False)
    assert (await save(pr_landing=True))["main_sync"] is False
    got = (await app.get(f"{PROJECT}/settings", headers=auth_headers)).json()
    assert got["main_sync"] is False
    async with async_session_factory() as db:
        assert (await db.get(Project, "proj-test")).main_sync_set_by_operator is True


def test_a_refused_push_is_classified():
    """D6, from git's own words."""
    assert main_sync.classify("! [rejected] main -> main (stale info)") == main_sync.LEASE
    assert main_sync.classify("remote: error: GH006: Protected branch update failed") == "protected"
    assert main_sync.classify("fatal: Authentication failed for 'https://x'") == "credentials"
    assert main_sync.classify("fatal: Could not resolve host: github.com") == "unreachable"
    assert (
        main_sync.classify("fatal: '/gone' does not appear to be a git repository") == "unreachable"
    )
    assert main_sync.classify("! [remote rejected] main -> main (pre-receive hook declined)") == (
        "rejected"
    )
    assert (
        main_sync.classify(
            "fatal: unable to access 'https://x/': The requested URL returned error: 403"
        )
        == "credentials"
    )


@pytest.mark.parametrize(
    "sha", ["715b120f441c22eaa5e04ac177a848aed5e85a42", "a403b120f441c22eaa5e04ac177a848aed401e42"]
)
def test_a_hook_rejection_is_rejected_whatever_digits_its_sha_or_path_hold(sha):
    """A `--porcelain` push echoes the pushed commit's sha, and the remote's path, in its refusal:
    a sha or path that happens to hold `401` or `403` is not an HTTP status, so a server hook's
    refusal stays `rejected` (waits for Sync now) rather than `credentials` (retried at every
    timed sync). Seen as a flaky `test_hook_rejection_waits_without_retry` on CI, 2026-12-01."""
    said = (
        "remote: denied by the server policy\n"
        "error: failed to push some refs to '/tmp/pytest-401/remote403/remote.git'\n"
        "To /tmp/pytest-401/remote403/remote.git\n"
        f"!\t{sha}:refs/heads/main\t[remote rejected] (pre-receive hook declined)\nDone"
    )
    assert main_sync.classify(said) == "rejected"


@pytest.mark.asyncio
async def test_an_unreachable_remote_is_shown_and_moves_nothing(
    app, auth_headers, bind_project_workspace, tmp_path
):
    repo, bare = await _project(tmp_path, bind_project_workspace)
    mine = _commit(repo, "operator.py", "x = 1\n", "the operator's own commit")
    git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))

    shown = (await app.post(f"{PROJECT}/main/sync", headers=auth_headers)).json()["sync"]

    assert shown["state"] == "unreachable" and "cannot be reached" in shown["reason"]
    assert _tip(repo) == mine
    git(repo, "remote", "set-url", "origin", str(bare))
    await _timed_tick()
    assert _remote(bare) == mine


# --- the-pull-request-host-is-one-interface FR-11: no host-named alias --------------------------


@pytest.mark.asyncio
async def test_host_named_aliases_are_gone(app, auth_headers):
    assert (await app.get(f"{PROJECT}/main/github", headers=auth_headers)).status_code == 404
    assert (await app.post(f"{PROJECT}/main/update", headers=auth_headers)).status_code == 404


def test_pull_request_view_names_the_selected_host():
    from hub import builds
    from hub.db.models import Build

    build = Build(landing=builds.LANDING_PULL_REQUEST)
    assert builds.pull_request_view(build)["host"] == {"key": "github", "name": "GitHub"}
    assert builds.pull_request_view(build, "github")["host"] == {"key": "github", "name": "GitHub"}
