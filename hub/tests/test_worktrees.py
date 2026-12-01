"""Tests for `hub.worktrees` (task 5, design.md Decision 7) against real, disposable git
repositories under `tmp_path` — never the real AgentWeave checkout (see `conftest.py`'s
`_no_real_worktree_provision` autouse fixture, which keeps every other test in this suite
from touching real git state via this module).
"""

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hub import worktrees

# Named import (not `resolve_agent_workspace(...)`) deliberately: the whole-suite
# autouse `_no_real_worktree_provision` fixture in conftest.py monkeypatches the module
# *attribute* so every other test's module-namespace lookup gets a no-op stub — a name bound
# here at collection time is a separate reference to the real function, unaffected by that
# patch, exactly like `test_launchability.py`'s direct imports of `probe_agent` et al.
from hub.worktrees import resolve_agent_workspace

from ._git_timeout import GIT_TIMEOUT

# conftest stubs `worktrees.ensure_task_worktree`; the real one is held here from import time.
_REAL_ENSURE_TASK_WORKTREE = worktrees.ensure_task_worktree


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, timeout=GIT_TIMEOUT
    )
    assert result.returncode == 0, result.stderr
    return result


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "test")
    (path / "f.txt").write_text("line1\nline2\nline3\n")
    (path / "README.md").write_text("hello\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base")
    return path


@pytest.fixture
def repo(tmp_path) -> Path:
    return _init_repo(tmp_path / "repo")


def test_is_git_repo_true_for_real_repo(repo):
    assert worktrees.is_git_repo(repo) is True


def test_is_git_repo_false_for_plain_directory(tmp_path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    assert worktrees.is_git_repo(plain) is False


def test_is_writing_agent_defaults_true():
    assert worktrees.is_writing_agent({}) is True
    assert worktrees.is_writing_agent({"runner": "claude"}) is True


def test_is_writing_agent_false_when_read_only():
    assert worktrees.is_writing_agent({"read_only": True}) is False


def test_ensure_worktree_creates_branch_and_directory(repo):
    path = worktrees.ensure_worktree(repo, "alice")
    assert path == worktrees.worktree_path(repo, "alice")
    assert path.is_dir()
    assert (path / "f.txt").read_text() == "line1\nline2\nline3\n"

    branches = _git(repo, "branch", "--list", "agentweave/alice").stdout
    assert "agentweave/alice" in branches

    worktree_list = _git(repo, "worktree", "list").stdout
    assert str(path) in worktree_list or path.name in worktree_list


def test_ensure_worktree_is_idempotent(repo):
    first = worktrees.ensure_worktree(repo, "bob")
    second = worktrees.ensure_worktree(repo, "bob")
    assert first == second
    assert first.is_dir()


def test_ensure_worktree_rejects_unregistered_existing_directory(repo):
    path = worktrees.worktree_path(repo, "occupied")
    path.mkdir(parents=True)
    (path / "untrusted.txt").write_text("not a linked worktree\n")

    with pytest.raises(worktrees.IsolationUnavailableError, match="registered git worktree"):
        worktrees.ensure_worktree(repo, "occupied")


def test_resolve_agent_workspace_isolates_writing_agent(repo):
    path = resolve_agent_workspace(repo, "carol", {})
    assert path == worktrees.worktree_path(repo, "carol")
    assert path.is_dir()


def test_resolve_agent_workspace_shares_checkout_for_read_only_agent(repo):
    path = resolve_agent_workspace(repo, "reader", {"read_only": True})
    assert path == repo
    assert not worktrees.worktree_path(repo, "reader").exists()


def test_resolve_agent_workspace_runs_writer_in_place_when_not_a_git_repo(tmp_path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()

    assert resolve_agent_workspace(plain, "dave", {}) == plain


def test_running_in_place_creates_no_repository_and_no_worktree(tmp_path):
    """The Hub does not make the project a repository in order to have an invariant hold."""
    plain = tmp_path / "not-a-repo"
    plain.mkdir()

    resolve_agent_workspace(plain, "dave", {})

    assert not (plain / ".git").exists()
    assert not worktrees.worktree_root(plain).exists()
    assert not worktrees.worktree_path(plain, "dave").exists()
    assert sorted(p.name for p in plain.iterdir()) == []


def test_two_writers_with_no_repository_both_get_the_project_directory(tmp_path):
    """The accepted arrangement of design.md Decision 7, settled by the operator: *"It's
    acceptable. The user has to deal with this."*

    Neither is refused and neither is given somewhere else to work — there is nowhere else. The
    Hub's whole obligation is telling them, which `test_workspace_posture_context.py` covers.
    Asserted here so that a later attempt to serialize, lock, or refuse the second writer has to
    delete a test that says why it should not.
    """
    plain = tmp_path / "not-a-repo"
    plain.mkdir()

    assert resolve_agent_workspace(plain, "one", {}) == plain
    assert resolve_agent_workspace(plain, "two", {}) == plain


def test_resolve_agent_workspace_does_not_fall_back_after_git_failure(repo, monkeypatch):
    """The distinction the change rests on: no repository degrades, a broken one does not.

    A project that *has* isolation must not silently lose it — falling back here would put a
    writing agent on the operator's primary checkout. If this test ever needs editing, the
    change that made it fail is wrong.
    """

    def fail(*args, **kwargs):
        raise worktrees.GitCommandError(["worktree", "add"], 1, "boom")

    monkeypatch.setattr(worktrees, "ensure_worktree", fail)

    with pytest.raises(worktrees.GitCommandError, match="boom"):
        resolve_agent_workspace(repo, "dave", {})


def test_symlinks_shared_dependency_dirs_into_new_worktree(repo):
    node_modules = repo / "node_modules"
    node_modules.mkdir()
    (node_modules / "pkg.txt").write_text("installed\n")

    path = worktrees.ensure_worktree(repo, "erin")
    linked = path / "node_modules"
    # Symlink creation can silently fail without privilege on Windows — assert
    # only that when it *does* succeed, the content is actually shared, not that
    # it always succeeds (see `_symlink_shared_dependencies`'s own docstring note).
    if linked.exists():
        assert (linked / "pkg.txt").read_text() == "installed\n"


def test_snapshot_worktree_commits_dirty_changes(repo):
    path = worktrees.ensure_worktree(repo, "frank")
    (path / "f.txt").write_text("frank was here\n")

    sha = worktrees.snapshot_worktree(path, "frank")
    assert sha is not None

    log = _git(path, "log", "-1", "--format=%s").stdout
    assert "frank" in log
    status = _git(path, "status", "--porcelain").stdout
    assert status.strip() == ""


def test_snapshot_worktree_returns_none_when_clean(repo):
    path = worktrees.ensure_worktree(repo, "grace")
    assert worktrees.snapshot_worktree(path, "grace") is None


def test_snapshot_worktree_does_not_require_operator_git_identity(repo):
    path = worktrees.ensure_worktree(repo, "identityless")
    _git(path, "config", "--unset", "user.email")
    _git(path, "config", "--unset", "user.name")
    (path / "f.txt").write_text("safe snapshot\n")

    assert worktrees.snapshot_worktree(path, "identityless") is not None


def test_release_worktree_reports_no_worktree_when_never_provisioned(repo):
    result = worktrees.release_worktree(repo, "nobody")
    assert result.released is False
    assert result.has_unmerged_work is False


def test_release_worktree_removes_directory_but_keeps_branch(repo):
    path = worktrees.ensure_worktree(repo, "henry")
    result = worktrees.release_worktree(repo, "henry")

    assert result.released is True
    assert not path.exists()
    branches = _git(repo, "branch", "--list", "agentweave/henry").stdout
    assert "agentweave/henry" in branches
    assert "henry" not in worktrees.list_agent_branches(repo)


def test_release_worktree_snapshots_and_reports_uncommitted_changes(repo):
    path = worktrees.ensure_worktree(repo, "iris")
    (path / "f.txt").write_text("iris's uncommitted edit\n")

    result = worktrees.release_worktree(repo, "iris")

    assert result.had_uncommitted_changes is True
    assert result.snapshot_commit is not None
    assert result.has_unmerged_work is True
    assert result.unmerged_commits == [result.snapshot_commit]


def test_release_worktree_reports_clean_agent_as_no_unmerged_work(repo):
    worktrees.ensure_worktree(repo, "jack")
    result = worktrees.release_worktree(repo, "jack")

    assert result.released is True
    assert result.had_uncommitted_changes is False
    assert result.has_unmerged_work is False


def test_ensure_worktree_reuses_existing_branch_after_release(repo):
    path = worktrees.ensure_worktree(repo, "kim")
    (path / "f.txt").write_text("kim's work\n")
    sha_before = worktrees.snapshot_worktree(path, "kim")
    worktrees.release_worktree(repo, "kim")

    reprovisioned = worktrees.ensure_worktree(repo, "kim")
    assert (reprovisioned / "f.txt").read_text() == "kim's work\n"
    log = _git(reprovisioned, "log", "-1", "--format=%H").stdout.strip()
    assert log == sha_before


def test_ensure_worktree_fast_forwards_merged_released_branch(repo):
    worktrees.ensure_worktree(repo, "lucy")
    worktrees.release_worktree(repo, "lucy")
    (repo / "new.txt").write_text("new primary content\n")
    _git(repo, "add", "new.txt")
    _git(repo, "commit", "-q", "-m", "advance primary")

    path = worktrees.ensure_worktree(repo, "lucy")

    assert (path / "new.txt").read_text() == "new primary content\n"


@pytest.mark.parametrize("agent", ["../escape", "nested/name", "", "x" * 33, "user", "USER"])
def test_agent_name_cannot_escape_worktree_namespace(repo, agent):
    with pytest.raises(ValueError, match="agent name"):
        worktrees.ensure_worktree(repo, agent)


def test_list_agent_branches_returns_only_provisioned_agents(repo):
    worktrees.ensure_worktree(repo, "liam")
    worktrees.ensure_worktree(repo, "mia")
    names = worktrees.list_agent_branches(repo)
    assert set(names) == {"liam", "mia"}


def test_list_agent_branches_empty_when_none_provisioned(repo):
    assert worktrees.list_agent_branches(repo) == []


def test_detect_conflicts_empty_when_no_overlap(repo):
    a = worktrees.ensure_worktree(repo, "noah")
    b = worktrees.ensure_worktree(repo, "olive")
    (a / "a-only.txt").write_text("noah's file\n")
    worktrees.snapshot_worktree(a, "noah")
    (b / "b-only.txt").write_text("olive's file\n")
    worktrees.snapshot_worktree(b, "olive")

    assert worktrees.detect_conflicts(repo) == []


def test_detect_conflicts_reports_diverging_agents_and_paths(repo):
    a = worktrees.ensure_worktree(repo, "penny")
    b = worktrees.ensure_worktree(repo, "quinn")
    (a / "f.txt").write_text("penny's version\n")
    worktrees.snapshot_worktree(a, "penny")
    (b / "f.txt").write_text("quinn's version\n")
    worktrees.snapshot_worktree(b, "quinn")

    reports = worktrees.detect_conflicts(repo)
    assert len(reports) == 1
    report = reports[0]
    assert {w.name for w in report.workspaces} == {"penny", "quinn"}
    assert {w.kind for w in report.workspaces} == {"agent"}
    assert {w.branch for w in report.workspaces} == {"agentweave/penny", "agentweave/quinn"}
    assert report.paths == ["f.txt"]


def test_detect_conflicts_ignores_agents_with_no_commits_yet(repo):
    worktrees.ensure_worktree(repo, "river")  # never edits anything
    worktrees.ensure_worktree(repo, "sage")
    assert worktrees.detect_conflicts(repo) == []


def _diverge_from_main(repo: Path, agent: str) -> None:
    """One agent edits `f.txt`, and the operator commits a different edit to it on `main`."""
    checkout = worktrees.ensure_worktree(repo, agent)
    (checkout / "f.txt").write_text(f"{agent}'s version\n")
    worktrees.snapshot_worktree(checkout, agent)
    (repo / "f.txt").write_text("the operator's version on main\n")
    _git(repo, "commit", "-q", "-am", "operator edit on main")


def test_a_workspace_that_will_not_merge_into_main_is_reported(repo):
    """F245: the base branch is not a Hub-owned checkout, so no pair ever included it, and
    *this work will not merge* -- the conflict an operator most needs -- was unreportable."""
    _diverge_from_main(repo, "wren")

    reports = worktrees.detect_conflicts(repo, "main")

    assert len(reports) == 1
    base, workspace = reports[0].workspaces
    assert (base.kind, base.name, base.branch) == (worktrees.MAIN_BRANCH_KIND, "main", "main")
    assert (workspace.kind, workspace.name) == ("agent", "wren")
    assert reports[0].paths == ["f.txt"]


def test_no_main_branch_or_an_unresolvable_one_checks_nothing_against_it(repo):
    _diverge_from_main(repo, "xander")

    assert worktrees.detect_conflicts(repo) == []
    assert worktrees.detect_conflicts(repo, "no-such-branch") == []


@pytest.mark.asyncio
async def test_worktree_endpoints_list_active_agents_and_their_conflicts(
    app, auth_headers, repo, bind_project_workspace
):
    await bind_project_workspace(repo)
    a = worktrees.ensure_worktree(repo, "taylor")
    b = worktrees.ensure_worktree(repo, "uma")
    (a / "f.txt").write_text("taylor\n")
    worktrees.snapshot_worktree(a, "taylor")
    (b / "f.txt").write_text("uma\n")
    worktrees.snapshot_worktree(b, "uma")

    listing = await app.get("/api/v1/projects/proj-test/worktrees", headers=auth_headers)
    conflicts = await app.get(
        "/api/v1/projects/proj-test/worktrees/conflicts", headers=auth_headers
    )

    assert listing.status_code == 200
    # `name`/`kind` since task 6.3 widened this listing past agents; both are agents here.
    assert {(item["kind"], item["name"]) for item in listing.json()["worktrees"]} == {
        ("agent", "taylor"),
        ("agent", "uma"),
    }
    assert conflicts.status_code == 200
    assert conflicts.json()["conflicts"] == [
        {
            "workspaces": [
                {"kind": "agent", "name": "taylor", "branch": "agentweave/taylor", "agent": None},
                {"kind": "agent", "name": "uma", "branch": "agentweave/uma", "agent": None},
            ],
            "paths": ["f.txt"],
        }
    ]


@pytest.mark.asyncio
async def test_the_conflicts_route_checks_against_the_projects_main_branch(
    app, auth_headers, repo, bind_project_workspace
):
    from hub.db.engine import async_session_factory
    from hub.db.models import Project

    await bind_project_workspace(repo)
    async with async_session_factory() as session:
        project = await session.get(Project, "proj-test")
        project.main_branch = "main"
        await session.commit()
    _diverge_from_main(repo, "yara")

    conflicts = await app.get(
        "/api/v1/projects/proj-test/worktrees/conflicts", headers=auth_headers
    )

    assert conflicts.status_code == 200
    assert conflicts.json()["conflicts"] == [
        {
            "workspaces": [
                {"kind": "main", "name": "main", "branch": "main", "agent": None},
                {"kind": "agent", "name": "yara", "branch": "agentweave/yara", "agent": None},
            ],
            "paths": ["f.txt"],
        }
    ]


@pytest.mark.asyncio
async def test_an_agents_workspace_reads_without_provisioning_one(
    app, auth_headers, add_agent, repo, bind_project_workspace
):
    """Opening an agent's configuration must not create its worktree.

    The panel answers from `worktree_path`/`branch_name`, which are pure — so an agent that has
    never run says where it *will* work rather than rendering blank, and looking at the page does
    not leave a checkout behind. Task 3.7 of 2026-08-08-agent-configuration-page.
    """
    await bind_project_workspace(repo)
    await add_agent("vera")

    resp = await app.get("/api/v1/projects/proj-test/worktrees/vera", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["isolated"] is True
    assert body["branch"] == "agentweave/vera"
    assert body["provisioned"] is False
    assert body["working_dir"] == str(repo / ".agentweave" / "worktrees" / "vera")
    assert not (repo / ".agentweave" / "worktrees" / "vera").exists()

    worktrees.ensure_worktree(repo, "vera")
    resp = await app.get("/api/v1/projects/proj-test/worktrees/vera", headers=auth_headers)
    assert resp.json()["provisioned"] is True


@pytest.mark.asyncio
async def test_a_read_only_agent_shares_the_project_checkout(
    app, auth_headers, add_agent, repo, bind_project_workspace
):
    """No branch and nothing to provision — reporting "not provisioned" would imply something
    is missing, when sharing the checkout is the whole arrangement."""
    await bind_project_workspace(repo)
    await add_agent("wren", config={"read_only": True})

    resp = await app.get("/api/v1/projects/proj-test/worktrees/wren", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["isolated"] is False
    assert body["branch"] is None
    assert body["provisioned"] is True
    assert body["working_dir"] == str(repo)


@pytest.mark.asyncio
async def test_a_writer_with_no_repository_shares_the_project_directory(
    app, auth_headers, add_agent, tmp_path, bind_project_workspace
):
    """Sharing, but not for the reason a read-only agent shares — and the difference is the only
    thing that tells the operator `git init` would change something.

    Nothing is failing, so nothing is reported as pending: `provisioned` is true because there is
    nothing left to provision, and `isolated` is false because no branch is coming.
    """
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    await bind_project_workspace(plain)
    await add_agent("xan")

    resp = await app.get("/api/v1/projects/proj-test/worktrees/xan", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["isolated"] is False
    assert body["branch"] is None
    assert body["provisioned"] is True
    assert body["working_dir"] == str(plain)
    assert "not a git repository" in body["unavailable_reason"]


@pytest.mark.asyncio
async def test_the_two_ways_of_sharing_the_project_directory_are_distinguishable(
    app, auth_headers, add_agent, repo, bind_project_workspace
):
    """A read-only agent in a repository and a writer with no repository both report
    `isolated: false` with the project directory. Only the second carries a reason, and without
    it the operator could not tell a configured choice from an absent repository."""
    await bind_project_workspace(repo)
    await add_agent("yuki", config={"read_only": True})

    resp = await app.get("/api/v1/projects/proj-test/worktrees/yuki", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["isolated"] is False
    assert resp.json()["unavailable_reason"] is None


@pytest.mark.asyncio
async def test_the_conflicts_route_is_not_read_as_an_agent_name(
    app, auth_headers, repo, bind_project_workspace
):
    """`/worktrees/conflicts` is a route, and `conflicts` is a legal agent name — declaration
    order is the only thing keeping the two apart, so it is worth a test."""
    await bind_project_workspace(repo)
    resp = await app.get("/api/v1/projects/proj-test/worktrees/conflicts", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["conflicts"] == []


@pytest.mark.asyncio
async def test_an_illegal_agent_name_is_refused(app, auth_headers, repo, bind_project_workspace):
    await bind_project_workspace(repo)
    resp = await app.get(
        "/api/v1/projects/proj-test/worktrees/not%20a%20name", headers=auth_headers
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_a_project_that_is_not_a_repository_says_so_on_both_lists(
    app, auth_headers, tmp_path, bind_project_workspace
):
    """F249. Both list routes answered `[]` for a project that is not a git repository, the same as
    a healthy one with no checkouts, and the panel then promised checkouts that would never come.
    They now say which it is, with the per-agent route's reason."""
    plain = tmp_path / "plain"
    plain.mkdir()
    await bind_project_workspace(plain)

    for route, key in (("worktrees", "worktrees"), ("worktrees/conflicts", "conflicts")):
        resp = await app.get(f"/api/v1/projects/proj-test/{route}", headers=auth_headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["repository"] is False
        assert body[key] == []
        assert "is not a git repository" in body["unavailable_reason"]
        assert "git init" in body["unavailable_reason"]


@pytest.mark.asyncio
async def test_a_repository_with_no_checkouts_is_still_a_repository(
    app, auth_headers, repo, bind_project_workspace
):
    await bind_project_workspace(repo)
    resp = await app.get("/api/v1/projects/proj-test/worktrees", headers=auth_headers)
    assert resp.json() == {"repository": True, "unavailable_reason": None, "worktrees": []}


@pytest.mark.asyncio
async def test_a_task_checkout_says_when_its_task_is_gone(
    app, auth_headers, repo, bind_project_workspace
):
    """F836: deleting a task keeps a checkout that held work. The listing said nothing about its
    task being gone, so the panel described a release ("when the task is approved or rejected")
    that can no longer happen."""
    await bind_project_workspace(repo)
    live = await app.post(
        "/api/v1/projects/proj-test/tasks", json={"title": "still here"}, headers=auth_headers
    )
    assert live.status_code == 201, live.text
    live_id = live.json()["id"]
    gone_id = "task-deadbeef0001"
    _REAL_ENSURE_TASK_WORKTREE(repo, live_id, "main")
    _REAL_ENSURE_TASK_WORKTREE(repo, gone_id, "main")

    listing = await app.get("/api/v1/projects/proj-test/worktrees", headers=auth_headers)

    assert listing.status_code == 200, listing.text
    gone = {
        item["name"]: item["task_deleted"]
        for item in listing.json()["worktrees"]
        if item["kind"] == "task"
    }
    assert gone == {live_id: False, gone_id: True}


# --- a half-removed task checkout (`a-pull-request-build-lands-every-task-...`, FR-10, FR-11) ---

HALF_REMOVED_TASK = "task-a1b2c3d4e5f6"
_REAL_RESOLVE_TURN_WORKSPACE = worktrees.resolve_turn_workspace
_HALF_REMOVED_REF = f"refs/heads/agentweave/task/{HALF_REMOVED_TASK}"


def _task_turn(repo: Path, monkeypatch) -> worktrees.ResolvedWorkspace:
    """A task turn's provisioning, through the real resolver and the real `ensure_task_worktree`."""
    monkeypatch.setattr(worktrees, "ensure_task_worktree", _REAL_ENSURE_TASK_WORKTREE)
    return _REAL_RESOLVE_TURN_WORKSPACE(repo, "builder", {}, task_id=HALF_REMOVED_TASK, base="main")


def _half_removed(repo: Path, monkeypatch) -> Path:
    """The task's checkout, with one commit of its own, then its `.git` link removed -- what a
    release that deregistered it and could not delete the folder leaves (F693)."""
    checkout = _task_turn(repo, monkeypatch).path
    (checkout / "own.txt").write_text("the task's own work\n")
    _git(checkout, "add", "own.txt")
    _git(checkout, "commit", "-q", "-m", "own work")
    (checkout / ".git").unlink()
    return checkout


def _registered_at(repo: Path, path: Path) -> str:
    """The branch git lists at *path*, or '' when it lists none there."""
    record = worktrees._registered_worktree_record(repo, path)
    return record.get("branch", "") if record is not None else ""


def _files(folder: Path) -> dict:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


def test_a_matching_half_removed_checkout_is_registered_again_in_place(repo, monkeypatch):
    checkout = _half_removed(repo, monkeypatch)
    before = _files(checkout)

    resolved = _task_turn(repo, monkeypatch)

    assert resolved.path == checkout
    assert resolved.replaced_note is None and resolved.notes == ()
    assert _registered_at(repo, checkout) == _HALF_REMOVED_REF
    top = Path(_git(checkout, "rev-parse", "--show-toplevel").stdout.strip())
    assert top.resolve() == checkout.resolve()
    assert _git(checkout, "status", "--porcelain").stdout.strip() == ""
    assert {k: v for k, v in _files(checkout).items() if k != ".git"} == before
    assert not list(checkout.parent.glob(f"{HALF_REMOVED_TASK}*.relink-*"))


def test_a_matching_folder_whose_registration_is_gone_is_registered_again(repo, monkeypatch):
    """The other half of "not its registered checkout": a `.git` link left, its registration gone."""
    checkout = _task_turn(repo, monkeypatch).path
    admin = Path(_git(checkout, "rev-parse", "--absolute-git-dir").stdout.strip())
    shutil.rmtree(admin)
    assert worktrees._registered_worktree_record(repo, checkout) is None
    assert (checkout / ".git").is_file()

    resolved = _task_turn(repo, monkeypatch)

    assert resolved.path == checkout and resolved.replaced_note is None
    assert _registered_at(repo, checkout) == _HALF_REMOVED_REF
    assert _git(checkout, "status", "--porcelain").stdout.strip() == ""


def test_differing_checkout_replaced(repo, monkeypatch):
    """`differing-checkout-replaced` (FR-11, D2): a fresh checkout at a new path, the old folder
    byte-for-byte unchanged, and the note naming the old path and '1 tracked file(s) differ'."""
    checkout = _half_removed(repo, monkeypatch)
    (checkout / "f.txt").write_text("edited and never committed\n")
    (checkout / "scratch.txt").write_text("untracked\n")
    before = _files(checkout)

    resolved = _task_turn(repo, monkeypatch)

    fresh = checkout.with_name(f"{HALF_REMOVED_TASK}-2")
    assert resolved.path == fresh
    assert _registered_at(repo, fresh) == _HALF_REMOVED_REF
    assert (fresh / "own.txt").read_text() == "the task's own work\n"
    assert _files(checkout) == before, "the old folder was changed"
    assert not (checkout / ".git").exists()
    note = resolved.replaced_note
    assert note is not None and note in resolved.notes
    assert note == (
        f"Checkout {checkout} was left behind: 1 tracked file(s) differ from "
        f"agentweave/task/{HALF_REMOVED_TASK}. A fresh checkout is at {fresh}; "
        "the old folder was not changed."
    )

    # Later turns run in the replacement, with nothing more to say.
    again = _task_turn(repo, monkeypatch)
    assert again.path == fresh and again.replaced_note is None and again.notes == ()
    assert worktrees.task_checkout_path(repo, HALF_REMOVED_TASK) == fresh
    assert [w.path for w in worktrees.list_workspace_branches(repo) if w.kind == "task"] == [
        fresh.resolve()
    ]

    # Releasing removes the replacement and still leaves the old folder exactly as it was.
    released = worktrees.release_task_worktree(repo, HALF_REMOVED_TASK)
    assert released.released and not fresh.exists()
    assert _files(checkout) == before


def test_a_missing_tracked_file_counts_as_differing(repo, monkeypatch):
    checkout = _half_removed(repo, monkeypatch)
    (checkout / "README.md").unlink()

    resolved = _task_turn(repo, monkeypatch)

    assert resolved.path == checkout.with_name(f"{HALF_REMOVED_TASK}-2")
    assert "1 tracked file(s) differ" in (resolved.replaced_note or "")
    assert not (checkout / "README.md").exists()


def test_line_endings_a_checkout_would_not_write_count_as_differing(repo, monkeypatch):
    """D2: "the content a checkout of that tip would write on this machine (line endings
    included)" -- a file git's clean filter would call equal still differs on disk.

    The attribute names `f.txt` alone: `*.txt` would also cover `_half_removed`'s `own.txt`,
    which `write_text` leaves LF on Linux where a checkout writes CRLF -- a second, real
    difference (PRBLE-8)."""
    (repo / ".gitattributes").write_text("f.txt eol=crlf\n")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-q", "-m", "crlf")
    checkout = _half_removed(repo, monkeypatch)
    assert (checkout / "f.txt").read_bytes() == b"line1\r\nline2\r\nline3\r\n"
    (checkout / "f.txt").write_bytes(b"line1\nline2\nline3\n")

    resolved = _task_turn(repo, monkeypatch)

    assert resolved.path == checkout.with_name(f"{HALF_REMOVED_TASK}-2")
    assert "1 tracked file(s) differ" in (resolved.replaced_note or "")


def test_the_lowest_free_suffix_is_taken(repo, monkeypatch):
    checkout = _half_removed(repo, monkeypatch)
    (checkout / "f.txt").write_text("differs\n")
    taken = checkout.with_name(f"{HALF_REMOVED_TASK}-2")
    taken.mkdir()
    (taken / "somebody-else.txt").write_text("x\n")

    resolved = _task_turn(repo, monkeypatch)

    assert resolved.path == checkout.with_name(f"{HALF_REMOVED_TASK}-3")
    assert (taken / "somebody-else.txt").read_text() == "x\n"


@pytest.mark.skipif(sys.platform != "win32", reason="a folder held open blocks removal on Windows")
def test_held_open_checkout_reused(repo, monkeypatch):
    """`held-open-checkout-reused` (FR-10, D5): on Windows, a matching half-removed checkout that
    another process holds open -- a child whose working directory it is -- is registered again
    at the same path and the turn runs there, where deleting or moving it is impossible."""
    checkout = _half_removed(repo, monkeypatch)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], cwd=checkout)
    try:
        time.sleep(0.5)
        # The folder really is held: it cannot be moved aside, the remedy the old refusal asked
        # for (and nor deleted, which is not tried: that would empty it before failing). Without
        # this the test could pass on a plain folder.
        with pytest.raises(OSError):
            checkout.rename(checkout.with_name("moved-aside"))

        resolved = _task_turn(repo, monkeypatch)

        assert resolved.path == checkout and resolved.replaced_note is None
        assert _registered_at(repo, checkout) == _HALF_REMOVED_REF
        assert _git(checkout, "status", "--porcelain").stdout.strip() == ""
        assert holder.poll() is None, "the holding process ended before provisioning"
    finally:
        holder.kill()
        holder.wait(timeout=30)
