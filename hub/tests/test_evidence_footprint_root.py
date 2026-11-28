"""A footprint names the work, not whatever the operator's checkout is sitting on.

The defect these tests exist for was found by driving the product, not by the suite: approving a task
merged `master` into `master`, recorded `outcome: merged`, and reported the requirement
`verified / integrated` while every line of the product sat on `agentweave/builder`.

**Why 19 passing tests missed it.** They used branch-switching inside a single repository with no
worktree, and the autouse `_default_project_workspace` fixture resolves any project to `tmp_path`. In
that shape the work and the checkout share a directory, so reading either one gives the same answer.
AgentWeave never produces that shape — it gives every agent its own checkout on its own branch.

So every test here uses `bind_project_workspace` (which restores the real resolver) and a real
worktree, and commits **inside** it: straight after provisioning, the worktree's HEAD and the project
checkout's HEAD are identical, and any assertion comparing them would pass without meaning anything.
"""

import subprocess
from pathlib import Path

import pytest

from hub import repo_hygiene, requirement_evidence, worktrees
from hub.agent_auth import hash_run_token
from hub.db.engine import async_session_factory
from hub.db.models import Agent, EvidenceFootprint, Run
from hub.spec_payload import SCHEMA_VERSION

from ._git_timeout import GIT_TIMEOUT

BASE = "/api/v1/projects/proj-test/project"
SUBMIT = "/api/v1/agent-actions/spec/documents"
AGENT_EVIDENCE = "/api/v1/agent-actions/spec/evidence"
OPERATOR_EVIDENCE = f"{BASE}/spec/evidence"
PATH = "spec/changes/footprint-demo/spec.json"

ALPHA = {"key": "alpha", "statement": "It records a check-in", "modal": "MUST"}

#: `conftest._no_real_worktree_provision` stubs this out suite-wide so no test shells out to real
#: `git worktree` against the checkout pytest was invoked from. Captured here at import time, before
#: the fixture runs, for the one test that needs the genuine article against a `tmp_path` repo.
_REAL_RESOLVE_AGENT_WORKSPACE = worktrees.resolve_agent_workspace
#: Same reason, for the three functions design D7's tests need against a real `tmp_path` repo.
_REAL_ENSURE_TASK_WORKTREE = worktrees.ensure_task_worktree
_REAL_RELEASE_TASK_WORKTREE = worktrees.release_task_worktree
_REAL_ENSURE_REVIEW_CHECKOUT = worktrees.ensure_review_checkout


def git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, timeout=GIT_TIMEOUT
    )


def init_repo(path: Path, branch: str = "master") -> Path:
    """A repository on *branch* with one commit.

    `master` by default, matching the project the live defect was found on — and deliberately the
    *second* name `MAIN_BRANCH_NAMES` tries, so a test cannot pass by accident of ordering.
    """
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", branch)
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "test")
    (path / "README.md").write_text("base\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "base")
    return path


def commit_in(worktree: Path, filename: str, content: str) -> str:
    """Commit inside the agent's own checkout, so its HEAD diverges from the project's."""
    (worktree / filename).write_text(content, encoding="utf-8")
    git(worktree, "add", filename)
    git(worktree, "commit", "-q", "-m", f"agent work on {filename}")
    return git(worktree, "rev-parse", "HEAD").stdout.strip()


def head_of(repo: Path, ref: str = "HEAD") -> str:
    return git(repo, "rev-parse", ref).stdout.strip()


@pytest.fixture
async def builder():
    async with async_session_factory() as session:
        session.add(Agent(id="ag-fp", project_id="proj-test", name="builder"))
        session.add(
            Run(
                id="run-fp",
                project_id="proj-test",
                agent="builder",
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token("aw_run_fp-secret"),
            )
        )
        await session.commit()
    return {"Authorization": "Bearer aw_run_fp-secret"}


async def make_document(app, auth_headers, run_headers):
    created = await app.post(
        f"{BASE}/documents", json={"path": PATH, "title": "Footprint demo"}, headers=auth_headers
    )
    assert created.status_code == 201, created.text
    saved = await app.post(
        SUBMIT,
        json={
            "path": PATH,
            "document": {
                "schema_version": SCHEMA_VERSION,
                "kind": "change-spec",
                "title": "Footprint demo",
                "requirements": [ALPHA],
            },
        },
        headers=run_headers,
    )
    assert saved.status_code == 200, saved.text


async def only_footprint() -> EvidenceFootprint:
    async with async_session_factory() as session:
        from sqlalchemy import select

        rows = (await session.execute(select(EvidenceFootprint))).scalars().all()
        assert len(rows) == 1, f"expected exactly one footprint, got {len(rows)}"
        return rows[0]


# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_evidence_is_footprinted_from_the_agents_worktree(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """The test that fails on the code which shipped the defect.

    It recorded the project checkout's `master` commit, with `reachable_from_main=True`, for work
    that existed only on the agent's branch.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    agent_commit = commit_in(worktree, "feature.py", "print('hi')\n")

    assert agent_commit != head_of(repo), "the worktree must have diverged or this proves nothing"

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.kind == "git"
    assert footprint.branch == "agentweave/builder"
    assert footprint.commit_sha == agent_commit
    assert footprint.commit_sha != head_of(repo)
    assert "feature.py" in (footprint.entries or {})
    assert footprint.reachable_from_main is False


@pytest.mark.asyncio
async def test_operator_evidence_is_footprinted_from_the_project_root(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """The operator's own checkout is the right answer for the operator.

    Also guarded by git itself: it refuses to check out a branch already checked out in a linked
    worktree, so the project checkout can never *be* an agent's branch.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    commit_in(worktree, "feature.py", "x\n")

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        OPERATOR_EVIDENCE,
        json={"identifier": "FR-1", "summary": "I looked at it myself"},
        headers=auth_headers,
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.branch == "master"
    assert footprint.commit_sha == head_of(repo)
    assert footprint.reachable_from_main is True


@pytest.mark.asyncio
async def test_an_agent_without_a_worktree_falls_back_and_creates_nothing(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """The load-bearing negative: it fails the "fix" that reaches for `ensure_worktree`.

    Provisioning a checkout as a side effect of recording evidence would change what was being
    measured, and would give every read path the power to write to the operator's repository.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "no worktree here"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.kind == "git"
    assert footprint.branch == "master"
    assert footprint.commit_sha == head_of(repo)
    assert not worktrees.worktree_path(repo, "builder").exists()


@pytest.mark.asyncio
async def test_an_unregistered_directory_is_not_the_agents_worktree(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """The trap a plausible implementation falls into.

    A git command run with `cwd` inside a directory git does not track walks up to the enclosing
    repository and answers about *that* — so a `.exists()` check would read the project checkout's
    HEAD while appearing to have verified the agent's worktree.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    stray = worktrees.worktree_path(repo, "builder")
    stray.mkdir(parents=True)
    (stray / "leftover.txt").write_text("not a worktree\n", encoding="utf-8")

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "stray directory"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.branch == "master"
    assert footprint.commit_sha == head_of(repo)


@pytest.mark.asyncio
async def test_a_project_without_a_repository_still_footprints_paths(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """A non-repository project is a supported shape and must not be made worse by any of this."""
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "README.md").write_text("no git here\n", encoding="utf-8")
    await bind_project_workspace(plain)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "no repository"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.kind == "paths"
    assert footprint.commit_sha is None


# ---------------------------------------------------------------------------
# The accessor itself
# ---------------------------------------------------------------------------


def test_existing_worktree_answers_only_for_a_registered_checkout(tmp_path):
    repo = init_repo(tmp_path / "repo")
    assert worktrees.existing_worktree(repo, "builder") is None

    provisioned = worktrees.ensure_worktree(repo, "builder")
    assert worktrees.existing_worktree(repo, "builder") == provisioned


def test_existing_worktree_creates_nothing(tmp_path):
    repo = init_repo(tmp_path / "repo")
    assert worktrees.existing_worktree(repo, "builder") is None
    assert not worktrees.worktree_root(repo).exists()


def test_existing_worktree_rejects_an_unregistered_directory(tmp_path):
    repo = init_repo(tmp_path / "repo")
    stray = worktrees.worktree_path(repo, "builder")
    stray.mkdir(parents=True)
    assert worktrees.existing_worktree(repo, "builder") is None


def test_existing_worktree_rejects_an_invalid_name(tmp_path):
    repo = init_repo(tmp_path / "repo")
    assert worktrees.existing_worktree(repo, "../escape") is None
    assert worktrees.existing_worktree(repo, "user") is None


# ---------------------------------------------------------------------------
# Reachability is re-answered
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reachability_is_re_answered_after_the_work_lands(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """Without this, the footprint fix would replace a false positive with a permanent false one.

    `reachable_from_main` is written once, at capture — and evidence is always recorded before the
    work is integrated, so the answer at that moment is "not yet" for every agent footprint.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    agent_commit = commit_in(worktree, "feature.py", "x\n")

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "tests pass"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text
    assert (await only_footprint()).reachable_from_main is False

    git(repo, "merge", "-q", "--no-ff", "-m", "integrate", agent_commit)

    async with async_session_factory() as session:
        updated = await requirement_evidence.refresh_reachability(
            session, "proj-test", repo, main_branch="master"
        )
        await session.commit()
    assert updated == 1
    assert (await only_footprint()).reachable_from_main is True


@pytest.mark.asyncio
async def test_reachability_prefers_the_configured_branch(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """A project integrating into `develop` has a `master` the guess would find first."""
    repo = init_repo(tmp_path / "repo")
    git(repo, "branch", "develop")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    agent_commit = commit_in(worktree, "feature.py", "x\n")

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "tests pass"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    git(repo, "checkout", "-q", "develop")
    git(repo, "merge", "-q", "--no-ff", "-m", "integrate", agent_commit)
    git(repo, "checkout", "-q", "master")

    async with async_session_factory() as session:
        # The guess would look at `master`, which does not have it.
        assert await requirement_evidence.refresh_reachability(session, "proj-test", repo) == 0
        assert (
            await requirement_evidence.refresh_reachability(
                session, "proj-test", repo, main_branch="develop"
            )
            == 1
        )
        await session.commit()
    assert (await only_footprint()).reachable_from_main is True


# ---------------------------------------------------------------------------
# End to end, and drift
# ---------------------------------------------------------------------------


async def _accept(app, auth_headers, evidence_id):
    decided = await app.post(
        f"{BASE}/spec/evidence/{evidence_id}/decision",
        json={"decision": "accepted"},
        headers=auth_headers,
    )
    assert decided.status_code == 200, decided.text


async def _set_main_branch(name):
    from hub.db.models import Project

    async with async_session_factory() as session:
        project = await session.get(Project, "proj-test")
        project.main_branch = name
        await session.commit()


@pytest.mark.asyncio
async def test_approving_work_from_a_worktree_puts_it_on_main(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """The whole change, end to end, in the arrangement the product actually creates.

    This is the run that reported `merged` while merging nothing.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    await _set_main_branch("master")
    worktree = worktrees.ensure_worktree(repo, "builder")
    agent_commit = commit_in(worktree, "feature.py", "print('shipped')\n")

    await make_document(app, auth_headers, builder)
    tasks = "/api/v1/projects/proj-test/tasks"
    created = await app.post(
        tasks, json={"title": "Build it", "requirement_ids": ["FR-1"]}, headers=auth_headers
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["id"]

    recorded = await app.post(
        AGENT_EVIDENCE,
        json={"identifier": "FR-1", "summary": "tests pass", "task_id": task_id},
        headers=builder,
    )
    assert recorded.status_code == 201, recorded.text
    await _accept(app, auth_headers, recorded.json()["id"])

    # Coverage tells the truth before the merge — the statement B3 built and this makes reachable.
    before = await app.get(f"{BASE}/spec/coverage", headers=auth_headers)
    assert before.json()["requirements"][0]["integration"] == "not_integrated"

    for status in ("assigned", "in_progress", "completed", "under_review", "approved"):
        moved = await app.patch(f"{tasks}/{task_id}", json={"status": status}, headers=auth_headers)
        assert moved.status_code == 200, moved.text

    merged_shas = git(repo, "log", "--format=%H", "master").stdout.split()
    assert agent_commit in merged_shas
    assert "feature.py" in git(repo, "ls-tree", "-r", "--name-only", "master").stdout

    rows = (await app.get(f"{tasks}/{task_id}/integrations", headers=auth_headers)).json()
    assert rows["integrations"][0]["outcome"] == "merged"
    assert rows["integrations"][0]["source_branch"] == "agentweave/builder"

    # The operator's checkout is untouched: still on master, still clean.
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "master"
    assert not git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip()

    # And coverage now says so — the assertion that fails without the reachability refresh.
    after = await app.get(f"{BASE}/spec/coverage", headers=auth_headers)
    assert after.json()["requirements"][0]["integration"] == "integrated"


@pytest.mark.asyncio
async def test_movement_on_main_is_not_drift_for_work_on_a_branch(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """Two legs, because the negative alone is satisfied by muting the feature entirely.

    Without the per-ref comparison, leg one raises a candidate for every accepted requirement at
    once — reporting "this is not on master", which coverage already says as `not_integrated`.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    commit_in(worktree, "feature.py", "original\n")

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "tests pass"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text
    await _accept(app, auth_headers, recorded.json()["id"])

    # Leg 1: the main line moves. That is integration's business, not drift's.
    (repo / "unrelated.md").write_text("operator's own work\n", encoding="utf-8")
    git(repo, "add", "unrelated.md")
    git(repo, "commit", "-q", "-m", "unrelated")
    quiet = await app.post(f"{BASE}/spec/drift/detect", headers=auth_headers)
    assert quiet.status_code == 200, quiet.text
    assert quiet.json()["raised"] == []

    # Leg 2: the branch the footprint names moves. That is drift.
    commit_in(worktree, "feature.py", "changed after it was accepted\n")
    raised = await app.post(f"{BASE}/spec/drift/detect", headers=auth_headers)
    assert raised.status_code == 200, raised.text
    assert len(raised.json()["raised"]) == 1


@pytest.mark.asyncio
async def test_a_footprint_whose_branch_is_gone_raises_nothing(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """Being unable to tell is not evidence that anything moved."""
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    commit_in(worktree, "feature.py", "x\n")

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "tests pass"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text
    await _accept(app, auth_headers, recorded.json()["id"])

    worktrees.release_worktree(repo, "builder")
    git(repo, "branch", "-D", "agentweave/builder")

    detected = await app.post(f"{BASE}/spec/drift/detect", headers=auth_headers)
    assert detected.status_code == 200, detected.text
    assert detected.json()["raised"] == []


# ---------------------------------------------------------------------------
# What the Hub puts in someone else's repository
# ---------------------------------------------------------------------------


def excludes_of(repo: Path) -> str:
    target = repo / ".git" / "info" / "exclude"
    return target.read_text(encoding="utf-8") if target.is_file() else ""


@pytest.mark.asyncio
async def test_registering_seeds_ignore_rules_for_the_hubs_own_files(
    bind_project_workspace, tmp_path
):
    """Agents commit what they find.

    Without this the first agent to run commits its own isolated checkout, and the operator inherits
    an `.agentweave/worktrees/` tree in their history having never chosen it. Observed twice.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)

    ignored = excludes_of(repo)
    assert ".agentweave/worktrees/" in ignored
    assert ".agentweave/logs/" in ignored

    # And git agrees, which is the only claim that matters.
    worktrees.ensure_worktree(repo, "builder")
    status = git(repo, "status", "--porcelain").stdout
    assert "worktrees" not in status


@pytest.mark.asyncio
async def test_the_rules_reach_the_agents_own_checkout(bind_project_workspace, tmp_path):
    """**This is the test the previous mechanism could not pass.**

    Seeding wrote a marked block into the project's `.gitignore`. That file is uncommitted, and an
    uncommitted `.gitignore` does not reach a linked worktree — `git status` inside one still reports
    `?? .agentweave/`. The worktree is exactly where the damage happens: a writing agent runs there
    and `snapshot_worktree` commits whatever is dirty, so the Hub's own scaffolding rode an agent's
    branch onto a real project's `master`.

    The old assertion ran `git status` in the *primary checkout*, where the uncommitted file does
    apply, so it passed while the product was broken.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")

    # Precisely what the Hub writes into the agent's cwd on every single turn.
    context = worktree / ".agentweave" / "context"
    context.mkdir(parents=True, exist_ok=True)
    (context / "builder.md").write_text("rendered turn context\n", encoding="utf-8")

    assert git(worktree, "status", "--porcelain").stdout.strip() == ""


@pytest.mark.asyncio
async def test_seeding_preserves_what_the_operator_already_ignored(
    bind_project_workspace, tmp_path
):
    """The exclude file is the operator's. Being registered is not a reason to reorder it."""
    repo = init_repo(tmp_path / "repo")
    target = repo / ".git" / "info" / "exclude"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# mine\nbuild/\n*.log\n", encoding="utf-8")

    await bind_project_workspace(repo)

    ignored = excludes_of(repo)
    assert ignored.startswith("# mine\nbuild/\n*.log\n")
    assert ".agentweave/worktrees/" in ignored


@pytest.mark.asyncio
async def test_a_later_release_can_add_a_pattern_to_an_already_seeded_project(
    bind_project_workspace, tmp_path
):
    """A blind "already seeded, skip" check strands every project on the patterns it first got.

    That is not hypothetical: `.agentweave/context/` was added after the first seeding shipped, and
    the projects needing it most are the ones seeded by the earlier release. The block is delimited,
    so it is rewritten in place and everything around it is left alone.
    """
    repo = init_repo(tmp_path / "repo")
    target = repo / ".git" / "info" / "exclude"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "# mine\n"
        f"{repo_hygiene.EXCLUDE_BEGIN}\n"
        ".agentweave/worktrees/\n"
        f"{repo_hygiene.EXCLUDE_END}\n"
        "# also mine\n",
        encoding="utf-8",
    )

    await bind_project_workspace(repo)

    ignored = excludes_of(repo)
    assert ".agentweave/context/" in ignored
    assert ignored.startswith("# mine\n")
    assert ignored.endswith("# also mine\n")
    assert ignored.count(repo_hygiene.EXCLUDE_BEGIN) == 1


@pytest.mark.asyncio
async def test_a_project_without_a_repository_gets_no_ignore_file(bind_project_workspace, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    await bind_project_workspace(plain)
    assert not (plain / ".git").exists()


@pytest.mark.asyncio
async def test_evidence_reports_the_work_it_describes(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """What a reviewer needs in order to accept evidence responsibly.

    Accepting evidence is a judgement about whether it demonstrates the requirement, and that is
    unanswerable without knowing which work it was taken against. A reviewer who could see
    `branch: master` on a builder's evidence would have caught the 2026-08-13 defect by eye.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    agent_commit = commit_in(worktree, "feature.py", "x\n")

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "tests pass"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    listed = await app.get(f"{BASE}/spec/evidence", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    one = listed.json()["evidence"][0]["id"]
    footprint = (await app.get(f"{BASE}/spec/evidence/{one}", headers=auth_headers)).json()[
        "footprint"
    ]
    assert footprint["branch"] == "agentweave/builder"
    assert footprint["commit_sha"] == agent_commit
    assert footprint["reachable_from_main"] is False


@pytest.mark.asyncio
async def test_merging_works_in_a_repository_with_no_configured_identity(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """The Hub supplies its own committer identity, never relying on the project's configuration.

    Found on the first real run of the integration path, not by this suite: every test repository
    here sets `user.email` in setup, so none of them could see it. A project the operator has not
    configured an identity in is an ordinary project — git simply refuses to commit there — and the
    Hub already supplies its own for worktree snapshots. Without the same on the merge, the Hub
    could create an agent's commits and then fail to integrate them:

        Committer identity unknown … unable to auto-detect email address
    """
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "master")
    # Deliberately no user.email / user.name. The agent's own commits still work because
    # `snapshot_worktree` supplies an identity; the merge has to do the same.
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-q", "-m", "base")

    await bind_project_workspace(repo)
    await _set_main_branch("master")
    worktree = worktrees.ensure_worktree(repo, "builder")

    (worktree / "feature.py").write_text("x\n", encoding="utf-8")
    git(worktree, "add", "feature.py")
    agent_commit = worktrees.snapshot_worktree(worktree, "builder")
    assert agent_commit, "the Hub must be able to commit in the worktree without configuration"

    await make_document(app, auth_headers, builder)
    tasks = "/api/v1/projects/proj-test/tasks"
    created = await app.post(
        tasks, json={"title": "Build it", "requirement_ids": ["FR-1"]}, headers=auth_headers
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["id"]

    recorded = await app.post(
        AGENT_EVIDENCE,
        json={"identifier": "FR-1", "summary": "tests pass", "task_id": task_id},
        headers=builder,
    )
    assert recorded.status_code == 201, recorded.text
    await _accept(app, auth_headers, recorded.json()["id"])

    for status in ("assigned", "in_progress", "completed", "under_review", "approved"):
        moved = await app.patch(f"{tasks}/{task_id}", json={"status": status}, headers=auth_headers)
        assert moved.status_code == 200, moved.text

    rows = (await app.get(f"{tasks}/{task_id}/integrations", headers=auth_headers)).json()
    assert rows["integrations"][0]["outcome"] == "merged", rows["integrations"]
    assert "feature.py" in git(repo, "ls-tree", "-r", "--name-only", "master").stdout


@pytest.mark.asyncio
async def test_an_already_registered_project_is_seeded_too(bind_project_workspace, tmp_path):
    """Seeding only new projects leaves it doing nothing for every project that already exists.

    Those are precisely the ones with the problem: their agents have already been committing. Found
    live — the seeding shipped and then silently did nothing for the project it was written for.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    assert (repo / ".git" / "info" / "exclude").is_file()

    # Simulate a project registered before this capability existed.
    (repo / ".git" / "info" / "exclude").unlink()
    await bind_project_workspace(repo)
    assert ".agentweave/worktrees/" in excludes_of(repo)


@pytest.mark.asyncio
async def test_a_registered_project_is_seeded_without_ever_registering_again(
    bind_project_workspace, tmp_path, monkeypatch
):
    """Registration is not a path a live project takes twice.

    `open_existing` runs when the operator opens a project; restarting the Hub does not send an
    already-registered project back through it. So seeding placed only there reaches new projects
    and nothing else — which is how the real reproduction still showed `?? .agentweave/worktrees/`
    after the fix had supposedly shipped. Resolving an agent's workspace is the funnel every
    triggered turn goes through, so the rules land there instead.
    """
    monkeypatch.setattr(worktrees, "resolve_agent_workspace", _REAL_RESOLVE_AGENT_WORKSPACE)
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    (repo / ".git" / "info" / "exclude").unlink()

    workspace = worktrees.resolve_agent_workspace(repo, "builder", {})

    assert ".agentweave/context/" in excludes_of(repo)
    assert git(workspace, "status", "--porcelain").stdout.strip() == ""


# ---------------------------------------------------------------------------
# Finding F71 — the operator's locator outranks the operator's checkout
# ---------------------------------------------------------------------------
#
# Found live 2026-08-27. An operator recorded evidence whose `locator` was the full sha of the
# commit carrying `flowreviewer`'s fix, sitting on that agent's branch; their own checkout was still
# on the pre-fix seed commit on `master`. The footprint captured the seed commit, and
# `commit_for_task_review` then returned it with `resolved: True` and no refusal — so a review turn
# would have been checked out to the buggy tree with total confidence, and `reachable_from_main: 1`
# would have told `task_integration` the fix was already shipped. It was not.
#
# `test_operator_evidence_is_footprinted_from_the_project_root` above is deliberately left alone: the
# checkout remains the right answer when the operator names nothing, which is most of the time. What
# changed is that an explicit commit is no longer ignored.


@pytest.mark.asyncio
async def test_operator_evidence_naming_a_commit_is_footprinted_at_that_commit(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """F71 exactly, in the shape it was found: the named commit is on another branch entirely."""
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    fix = commit_in(worktree, "cart.py", "import math\n")

    assert fix != head_of(
        repo
    ), "the named commit must not be the checkout's, or this proves nothing"

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        OPERATOR_EVIDENCE,
        json={"identifier": "FR-1", "summary": "the fix is in this commit", "locator": fix},
        headers=auth_headers,
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.commit_sha == fix, "the footprint names the commit the operator named"
    assert footprint.commit_sha != head_of(repo), "and not the operator's own checkout"
    assert "cart.py" in (footprint.entries or {}), "the tree is the named commit's tree"
    assert footprint.reachable_from_main is False, (
        "the whole harm of F71: an unmerged fix read as already on master, and integration "
        "merges on exactly this field"
    )
    assert (
        footprint.branch == "agentweave/builder"
    ), "the branch whose tip is that commit -- what integration would target"


@pytest.mark.asyncio
async def test_the_recording_response_reports_the_footprint(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """The second half of F71, and the cheaper half.

    This handler was the only `_evidence_view` call site in `spec.py` that passed no footprint, so
    the response said `footprint: null` even when one was captured — at the exact moment the
    operator is looking and a wrong commit would cost nothing to notice.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        OPERATOR_EVIDENCE,
        json={"identifier": "FR-1", "summary": "I looked at it myself"},
        headers=auth_headers,
    )
    assert recorded.status_code == 201, recorded.text

    footprint = recorded.json()["footprint"]
    assert footprint is not None, "a captured footprint must not be reported as null"
    assert footprint["commit_sha"] == head_of(repo)
    assert footprint["branch"] == "master"
    assert footprint["reachable_from_main"] is True


@pytest.mark.asyncio
async def test_a_locator_naming_an_unknown_commit_is_refused(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """Refused, not quietly footprinted at HEAD — falling back is F71 reproduced.

    The operator has said most clearly what they mean here, and the one thing worse than not
    knowing which tree the evidence describes is confidently recording a different one.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        OPERATOR_EVIDENCE,
        json={"identifier": "FR-1", "summary": "over there", "locator": "0" * 40},
        headers=auth_headers,
    )

    assert recorded.status_code == 409, recorded.text
    assert recorded.json()["detail"]["code"] == "locator_commit_unknown"

    async with async_session_factory() as session:
        from sqlalchemy import select as _select

        assert (await session.execute(_select(EvidenceFootprint))).scalars().all() == []


@pytest.mark.asyncio
async def test_a_locator_that_is_a_path_still_footprints_the_checkout(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """`locator` usually holds a *path*, and a path is not a revision.

    `evidence_locator_exists` resolves it as one, so reading file names as commit-ishes would be a
    guess with a refusal attached. Only a bare git object name counts.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        OPERATOR_EVIDENCE,
        json={"identifier": "FR-1", "summary": "see the file", "locator": "README.md"},
        headers=auth_headers,
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.commit_sha == head_of(repo)


@pytest.mark.asyncio
async def test_an_agents_locator_does_not_move_its_footprint(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """Operators only, and this is the reason stated as a test.

    An agent's footprint is deliberately its worktree's HEAD, uncommitted work and all, and
    `restamp_run_footprints` corrects it once the Hub commits the turn. Letting a locator move it
    would fight that mechanism rather than improve it — the agent's *own* work is precisely what is
    not yet in any commit it could name.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    agent_commit = commit_in(worktree, "feature.py", "print('hi')\n")
    base = head_of(repo)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE,
        json={"identifier": "FR-1", "summary": "ran the tests", "locator": base},
        headers=builder,
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.commit_sha == agent_commit, "the worktree's HEAD, not the locator's commit"


# --- the footprint follows the workspace the run was given (design D7, tasks 7.3-7.5) ---------


async def _record_workspace_dir(run_id: str, directory) -> None:
    """Set `Run.workspace_dir`, the way the trigger does at spawn."""
    async with async_session_factory() as session:
        run = await session.get(Run, run_id)
        run.workspace_dir = str(directory)
        await session.commit()


@pytest.mark.asyncio
async def test_a_task_bound_turns_evidence_is_footprinted_at_the_task_checkout(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """Task 7.3. The agent-name derivation gives the per-agent checkout, which is not where a
    task-bound turn ran — so the footprint described a tree the work is not in.

    The agent's own worktree is provisioned *and committed to* here, with different content, so
    the assertion cannot pass by the two directories happening to agree.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)

    own = worktrees.ensure_worktree(repo, "builder")
    commit_in(own, "not_this_one.py", "wrong tree\n")

    task_checkout = _REAL_ENSURE_TASK_WORKTREE(repo, "task-aa11bb22cc33", head_of(repo), ())
    task_commit = commit_in(task_checkout, "the_work.py", "print('hi')\n")
    await _record_workspace_dir("run-fp", task_checkout)

    assert task_commit != head_of(own), "the two checkouts must differ or this proves nothing"

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.commit_sha == task_commit
    assert footprint.branch == worktrees.task_branch_name("task-aa11bb22cc33")
    assert "the_work.py" in (footprint.entries or {})
    assert "not_this_one.py" not in (footprint.entries or {})


@pytest.mark.asyncio
async def test_a_reviewers_evidence_is_footprinted_at_the_tree_it_reviewed(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """Task 7.4, and a behaviour change: today's answer is wrong.

    A review run binds to the task it is inspecting but executes in a **detached** review
    checkout. Deriving from the actor's name footprints it at the reviewer's own worktree — a tree
    it never looked at — so a reviewer's evidence described its own unrelated work.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)

    # The reviewer has a checkout of its own, carrying something else entirely. That is what the
    # old derivation would have named.
    own = worktrees.ensure_worktree(repo, "builder")
    commit_in(own, "reviewers_own_work.py", "unrelated\n")

    # The tree under review: work committed on another branch, then checked out detached.
    authored = _REAL_ENSURE_TASK_WORKTREE(repo, "task-dd44ee55ff66", head_of(repo), ())
    reviewed_commit = commit_in(authored, "under_review.py", "the change\n")

    review_checkout = _REAL_ENSURE_REVIEW_CHECKOUT(repo, "builder", reviewed_commit)
    await _record_workspace_dir("run-fp", review_checkout)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "reviewed it"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.commit_sha == reviewed_commit
    assert footprint.commit_sha != head_of(own)
    assert "under_review.py" in (footprint.entries or {})
    assert "reviewers_own_work.py" not in (footprint.entries or {})


@pytest.mark.asyncio
async def test_a_released_workspace_falls_back_rather_than_naming_a_missing_directory(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """Task 7.5. A task's checkout is removed when the task reaches a terminal status (design D5),
    so a recorded directory can legitimately stop existing. The fallback is the behaviour this
    code already had, not a new failure mode.

    Asserted against the *agent's own* checkout rather than the project root, because that is what
    the pre-D7 derivation answers for an agent — this test pins that the fallback is genuinely the
    old path and not merely "something that did not crash".
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)

    own = worktrees.ensure_worktree(repo, "builder")
    own_commit = commit_in(own, "agent_work.py", "still here\n")

    task_checkout = _REAL_ENSURE_TASK_WORKTREE(repo, "task-aa11bb22cc33", head_of(repo), ())
    await _record_workspace_dir("run-fp", task_checkout)
    _REAL_RELEASE_TASK_WORKTREE(repo, "task-aa11bb22cc33")
    assert not task_checkout.exists()

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.commit_sha == own_commit
    assert footprint.branch == "agentweave/builder"


@pytest.mark.asyncio
async def test_a_task_bound_agent_whose_checkout_was_released_is_footprinted_at_the_task_branch(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """F166, a-footprint-names-the-line-of-work-its-commit-is-on (D3). Same staging as the unbound
    test above plus `Run.task_id`: release snapshotted the work onto the task branch, so the
    footprint names that branch's tip - not the agent's own checkout, and not the main branch."""
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)

    own = worktrees.ensure_worktree(repo, "builder")
    own_commit = commit_in(own, "agent_work.py", "not the task's\n")

    task_id = "task-aa11bb22cc33"
    task_checkout = _REAL_ENSURE_TASK_WORKTREE(repo, task_id, head_of(repo), ())
    task_commit = commit_in(task_checkout, "the_work.py", "the work\n")
    await _record_workspace_dir("run-fp", task_checkout)
    async with async_session_factory() as session:
        (await session.get(Run, "run-fp")).task_id = task_id
        await session.commit()
    _REAL_RELEASE_TASK_WORKTREE(repo, task_id)
    assert not task_checkout.exists()

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.commit_sha == task_commit
    assert footprint.commit_sha not in (own_commit, head_of(repo, "main"))
    assert footprint.branch == worktrees.task_branch_name(task_id)


@pytest.mark.asyncio
async def test_a_run_predating_the_column_keeps_the_behaviour_it_had(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """`workspace_dir` is nullable and not backfilled: a run recorded before it existed resolves
    the way it always did. Stated as its own test because "NULL means not recorded" is the whole
    reason there is no backfill."""
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    own = worktrees.ensure_worktree(repo, "builder")
    own_commit = commit_in(own, "agent_work.py", "print('hi')\n")

    async with async_session_factory() as session:
        assert (await session.get(Run, "run-fp")).workspace_dir is None

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    assert (await only_footprint()).commit_sha == own_commit


# --- what the run wrote outside that tree (phase 5, design D7) ---------------------------------


async def _record_outside_writes(run_id: str, value) -> None:
    """Set `Run.outside_workspace_writes`, the way `OutsideWriteRecorder` does mid-turn.

    The value shape is the recorder's own — `{kind, name, tool, path, calls}` per destination, first
    path wins — and is written here rather than driven through a turn because these tests are about
    what *evidence footprinting* does with the column. `test_outside_write_record.py` owns proving
    that the column gets written at all; driving a turn here as well would prove that twice and this
    once.
    """
    async with async_session_factory() as session:
        run = await session.get(Run, run_id)
        run.outside_workspace_writes = value
        await session.commit()


STRAY_WRITE = [
    {
        "kind": "outside",
        "name": "elsewhere",
        "tool": "Write",
        "path": "/tmp/elsewhere/patch.py",
        "calls": 2,
    }
]


@pytest.mark.asyncio
async def test_a_run_that_wrote_outside_says_so_on_its_footprint(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """The footprint stops implying a completeness it cannot have.

    `commit_sha` and `entries` still describe the agent's own checkout — that is the point of D7 —
    so the only thing that can tell a reviewer this tree is missing part of the run's work is this
    field. Asserted alongside the unchanged commit, because either half on its own is a different
    behaviour from the one specified.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    agent_commit = commit_in(worktree, "feature.py", "print('hi')\n")
    await _record_outside_writes("run-fp", STRAY_WRITE)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.outside_workspace_writes == STRAY_WRITE
    assert footprint.commit_sha == agent_commit
    assert footprint.branch == "agentweave/builder"


@pytest.mark.asyncio
async def test_the_recording_response_reports_that_the_run_wrote_outside(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """Task 5.4, on the only response that can carry this fact to the one who caused it.

    A footprint's `outside_workspace_writes` is non-empty only for a *run*, and the operator's
    recording response — the one F71 taught to report its footprint — is never a run's. So the
    agent's own recording response now reports its footprint too: this is the moment the recorder
    is looking, and the last one at which they can say the evidence names a tree missing their work.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    agent_commit = commit_in(worktree, "feature.py", "print('hi')\n")
    await _record_outside_writes("run-fp", STRAY_WRITE)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    reported = recorded.json()["footprint"]
    assert reported is not None, "a captured footprint must not be reported as null"
    assert reported["outside_workspace_writes"] == STRAY_WRITE
    assert reported["commit_sha"] == agent_commit


@pytest.mark.asyncio
async def test_an_outside_write_does_not_move_the_footprint(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """The "fix" this test exists to fail: footprinting the tree that was written to instead.

    The stray destination is a *real repository with its own commit*, so an implementation that
    followed the recorded path would produce a footprint passing every other assertion in this file
    — a plausible commit, a plausible branch, a plausible tree — while describing somebody else's
    work. D7 refuses it because there may be several such trees and one may be the operator's own
    checkout.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    agent_commit = commit_in(worktree, "feature.py", "print('hi')\n")

    stray = init_repo(tmp_path / "elsewhere", branch="unrelated")
    stray_commit = commit_in(stray, "escaped.py", "written outside\n")
    assert stray_commit != agent_commit

    await _record_outside_writes(
        "run-fp",
        [
            {
                "kind": "outside",
                "name": "elsewhere",
                "tool": "Write",
                "path": str(stray / "escaped.py"),
                "calls": 1,
            }
        ],
    )

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.commit_sha == agent_commit
    assert footprint.commit_sha != stray_commit
    assert footprint.branch == "agentweave/builder"
    assert "escaped.py" not in (footprint.entries or {})


@pytest.mark.asyncio
async def test_an_outside_write_does_not_refuse_the_evidence(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """An observation must not become a gate.

    Recording refuses in exactly two shipped cases — a duplicate, and a locator naming a commit the
    repository does not have — and neither is this. Turning an escaped write into a third would
    build, through the evidence door, the containment this change is forbidden to build.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    commit_in(worktree, "feature.py", "print('hi')\n")
    await _record_outside_writes("run-fp", STRAY_WRITE)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["review_state"] == "awaiting"
    assert (await only_footprint()).outside_workspace_writes == STRAY_WRITE


@pytest.mark.asyncio
async def test_a_watched_run_that_stayed_put_records_the_empty_list(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """`[]` is an answer: watched, and nothing left the workspace.

    Paired with the test below it, which is the same code path with nothing recorded. The pair is
    the point — a reader that collapses `[]` and `None` into "clean" has turned "nobody looked"
    into a confinement claim the product does not make.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    commit_in(worktree, "feature.py", "print('hi')\n")
    await _record_outside_writes("run-fp", [])

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.outside_workspace_writes == []
    assert footprint.outside_workspace_writes is not None
    assert recorded.json()["footprint"]["outside_workspace_writes"] == []


@pytest.mark.asyncio
async def test_a_run_nobody_watched_leaves_the_footprint_unobserved(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """`None` is the other answer: nobody was watching, so nothing is claimed.

    A run predating the column reaches here, and so does an operator, who has no run at all — the
    read is by `run_id` and theirs is NULL.
    """
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)
    worktree = worktrees.ensure_worktree(repo, "builder")
    commit_in(worktree, "feature.py", "print('hi')\n")

    async with async_session_factory() as session:
        assert (await session.get(Run, "run-fp")).outside_workspace_writes is None

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        AGENT_EVIDENCE, json={"identifier": "FR-1", "summary": "ran the tests"}, headers=builder
    )
    assert recorded.status_code == 201, recorded.text

    footprint = await only_footprint()
    assert footprint.outside_workspace_writes is None
    assert recorded.json()["footprint"]["outside_workspace_writes"] is None


@pytest.mark.asyncio
async def test_the_decision_response_reports_the_footprint(
    app, auth_headers, builder, bind_project_workspace, tmp_path
):
    """F657: the decision answered `footprint: null` while `GET /spec/evidence` showed one."""
    repo = init_repo(tmp_path / "repo")
    await bind_project_workspace(repo)

    await make_document(app, auth_headers, builder)
    recorded = await app.post(
        OPERATOR_EVIDENCE,
        json={"identifier": "FR-1", "summary": "I looked at it myself"},
        headers=auth_headers,
    )
    assert recorded.status_code == 201, recorded.text

    decided = await app.post(
        f"{BASE}/spec/evidence/{recorded.json()['id']}/decision",
        json={"decision": "rejected", "reason": "not enough"},
        headers=auth_headers,
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["footprint"] == recorded.json()["footprint"]
