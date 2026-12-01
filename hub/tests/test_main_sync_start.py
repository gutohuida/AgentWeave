"""New work starts from the shared main (`local-and-github-main-stay-in-sync`), task
`start-from-shared-main`: FR-5 (a direct build on a protected main is refused at its start) and
FR-10 (a new task's checkout is cut after a sync, from the main it left, or from the remote's main
when the two could not be made one commit, and the task says so).

Real git against a local bare repository as the remote, as in `test_main_sync.py`, whose fixtures
these reuse. The host's protection read is stubbed (`builds.main_protection`): GitHub is never
asked.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from sqlalchemy import select

from hub import builds, pr_hosts, task_workspace
from hub.api.v1 import agent_trigger
from hub.db.engine import async_session_factory
from hub.db.models import Build, EventLog
from hub.pr_hosts import github as github_host

from .test_a_build_has_a_driver_a_level_and_its_people import (
    _approved,
    _build,
    _document,
    _roster_rows,
    _rows,
    author_headers,  # noqa: F401 -- a fixture
)
from .test_main_sync import (
    _commit,
    _project,
    _push_from_elsewhere,
    _remote,
    _set,
    _start_a_task,
    _tip,
)
from .test_task_integration import git
from .test_turn_workspace import BOUND_TASK

RULE = "a ruleset of example/example requires a pull request for every change to main"


async def _base_notes():
    await agent_trigger.settle_base_notes()
    async with async_session_factory() as db:
        rows = await db.execute(
            select(EventLog).where(EventLog.event_type == task_workspace.TASK_BASE_FROM_REMOTE)
        )
        return [row.data for row in rows.scalars().all()]


# --- FR-5: a direct build on a protected main is refused at its start ---------------------------


@pytest.mark.asyncio
async def test_protected_main_refused_at_start(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    await _project(tmp_path, bind_project_workspace)
    asked: list = []

    def protected(root, branch, setting="auto"):
        asked.append(branch)
        return RULE

    monkeypatch.setattr(builds, "main_protection", protected)
    await _roster_rows("dev", "qa")
    await _approved(app, auth_headers, author_headers, _document())

    refused = await _build(app, auth_headers, driver="hand", landing="main")

    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "main_protected"
    assert RULE in detail["message"] and "land directly on main" in detail["message"]
    assert asked == ["main"]
    assert await _rows(Build) == []

    # A pull-request build still starts, and is not asked about protection.
    await _set(pr_landing=True)
    monkeypatch.setattr(pr_hosts, "readiness", lambda root, setting="auto": None)
    built = await _build(app, auth_headers, driver="hand", landing="pull_request")
    assert built.status_code == 200, built.text
    (build,) = await _rows(Build)
    assert build.landing == "pull_request"
    assert asked == ["main"]


@pytest.mark.asyncio
async def test_an_unprotected_main_starts_a_direct_build_after_a_sync(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    """The read answering nothing lets the build start, and the start syncs: the operator's
    commit is on the remote once the build exists (FR-6, D7)."""
    repo, bare = await _project(tmp_path, bind_project_workspace)
    monkeypatch.setattr(builds, "main_protection", lambda root, branch, setting="auto": None)
    mine = _commit(repo, "operator.py", "x = 1\n", "the operator's own commit")
    await _roster_rows("dev", "qa")
    await _approved(app, auth_headers, author_headers, _document())

    built = await _build(app, auth_headers, driver="hand", landing="main")

    assert built.status_code == 200, built.text
    assert _remote(bare) == mine


@pytest.mark.asyncio
async def test_a_project_that_does_not_sync_is_never_asked_about_protection(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    """FR-12: with the sync off a direct landing pushes nothing, so no host is asked."""
    await _project(tmp_path, bind_project_workspace, sync=False)

    def never(root, branch, setting="auto"):
        raise AssertionError("the protection read ran for a project that does not sync")

    monkeypatch.setattr(builds, "main_protection", never)
    await _roster_rows("dev", "qa")
    await _approved(app, auth_headers, author_headers, _document())

    built = await _build(app, auth_headers, driver="hand", landing="main")
    assert built.status_code == 200, built.text


def test_the_protection_read_finds_a_ruleset_requiring_pull_requests(tmp_path, monkeypatch):
    """`builds.main_protection` reads the rules applying to the branch, the one `gh api` GET the Hub
    is allowed for it, and names a `pull_request` rule; other rules, or a failed read, are not a
    refusal."""
    calls: list = []
    answer: dict = {}

    def run_gh(root, args):
        calls.append(args)
        return subprocess.CompletedProcess(args, answer["code"], answer["out"], "")

    monkeypatch.setattr(
        pr_hosts,
        "select",
        lambda root, setting="auto": pr_hosts.Selected(github_host.HOST, "origin", "github.com"),
    )
    monkeypatch.setattr(github_host, "github_repo", lambda root, remote: "example/example")
    monkeypatch.setattr(github_host, "_run_gh", run_gh)

    answer.update(code=0, out=json.dumps([{"type": "pull_request", "ruleset_source": "ex/ex"}]))
    found = builds.main_protection(tmp_path, "main")
    assert found is not None and "ex/ex" in found and "pull request" in found
    assert calls == [["api", "repos/example/example/rules/branches/main"]]

    answer.update(code=0, out=json.dumps([{"type": "deletion"}, {"type": "non_fast_forward"}]))
    assert builds.main_protection(tmp_path, "main") is None
    answer.update(code=1, out="")
    assert builds.main_protection(tmp_path, "main") is None
    monkeypatch.setattr(github_host, "github_repo", lambda root, remote: None)
    assert builds.main_protection(tmp_path, "main") is None


def test_the_protection_read_finds_classic_protection_requiring_pull_requests(
    tmp_path, monkeypatch
):
    """Classic branch protection is not a ruleset: where no ruleset requires pull requests,
    `builds.main_protection` reads the branch's protection (through `pr_hosts.github.gh`, so the
    allowlist passes it) and a `required_pull_request_reviews` there is a refusal. Protection
    requiring only status checks, an unprotected branch (GitHub's 404) and a non-admin's 403 are
    not; a push git refuses is classified then (D6)."""
    calls: list = []
    answers: dict = {}

    def run_gh(root, args):
        calls.append(args)
        code, out = answers[args[1]]
        return subprocess.CompletedProcess(args, code, out, "")

    rules = "repos/example/example/rules/branches/main"
    protection = "repos/example/example/branches/main/protection"
    monkeypatch.setattr(
        pr_hosts,
        "select",
        lambda root, setting="auto": pr_hosts.Selected(github_host.HOST, "origin", "github.com"),
    )
    monkeypatch.setattr(github_host, "github_repo", lambda root, remote: "example/example")
    monkeypatch.setattr(github_host, "_run_gh", run_gh)

    answers[rules] = (0, "[]")
    answers[protection] = (
        0,
        json.dumps({"required_pull_request_reviews": {"required_approving_review_count": 0}}),
    )
    found = builds.main_protection(tmp_path, "main")
    assert found is not None and "branch protection" in found and "pull request" in found
    assert calls == [["api", rules], ["api", protection]]

    answers[protection] = (0, json.dumps({"required_status_checks": {"contexts": ["ci"]}}))
    assert builds.main_protection(tmp_path, "main") is None
    answers[protection] = (1, '{"message": "Branch not protected"}')
    assert builds.main_protection(tmp_path, "main") is None
    answers[protection] = (1, '{"message": "Not Found"}')
    assert builds.main_protection(tmp_path, "main") is None

    calls.clear()
    answers[rules] = (0, json.dumps([{"type": "pull_request", "ruleset_source": "ex/ex"}]))
    assert "ruleset" in (builds.main_protection(tmp_path, "main") or "")
    assert calls == [["api", rules]]


# --- FR-10: a new task's checkout starts from the shared main ------------------------------------


@pytest.mark.asyncio
async def test_new_task_starts_from_synced_main(
    app, auth_headers, bind_runner, bind_project_workspace, tmp_path, monkeypatch
):
    repo, bare = await _project(tmp_path, bind_project_workspace)
    theirs = _push_from_elsewhere(tmp_path, bare, "theirs.py", "t = 1\n")
    assert _tip(repo) != theirs

    checkout = await _start_a_task(app, auth_headers, bind_runner, monkeypatch, {"bare": bare})

    branch = f"agentweave/task/{BOUND_TASK}"
    assert git(repo, "merge-base", branch, theirs).stdout.strip() == theirs
    assert _tip(checkout, "HEAD") == theirs == _tip(repo) == _remote(bare)
    assert await _base_notes() == []


@pytest.mark.asyncio
async def test_unsyncable_task_starts_from_remote_and_says_so(
    app, auth_headers, bind_runner, bind_project_workspace, tmp_path, monkeypatch
):
    repo, bare = await _project(tmp_path, bind_project_workspace)
    theirs = _push_from_elsewhere(tmp_path, bare, "README.md", "theirs\n")
    mine = _commit(repo, "README.md", "mine\n", "the operator's conflicting edit")

    checkout = await _start_a_task(app, auth_headers, bind_runner, monkeypatch, {"bare": bare})

    # The sync could not merge them: neither main moved ...
    assert _tip(repo) == mine and _remote(bare) == theirs
    # ... and the checkout started from the remote's main as fetched, not the local one.
    assert _tip(checkout, "HEAD") == theirs
    assert (checkout / "README.md").read_text(encoding="utf-8") == "theirs\n"
    assert git(checkout, "merge-base", "--is-ancestor", mine, "HEAD").returncode != 0
    # The task carries the note that main is split.
    (note,) = await _base_notes()
    assert note["task_id"] == BOUND_TASK
    assert (note["local"], note["remote_tip"]) == (mine, theirs)
    assert note["state"] == "split" and "README.md" in note["reason"]
    # ... and says so on the task: the story the drawer reads tells it (LRMSS-7).
    story = await app.get(
        f"/api/v1/projects/proj-test/tasks/{BOUND_TASK}/story", headers=auth_headers
    )
    assert story.status_code == 200, story.text
    (told,) = [e for e in story.json()["events"] if e["kind"] == "base_from_remote"]
    assert (told["local"], told["remote_tip"], told["state"]) == (mine, theirs, "split")
    assert told["branch"] == "main" and told["remote"] and "README.md" in told["reason"]


def test_a_split_note_is_said_to_the_turn():
    note = {
        "task_id": BOUND_TASK,
        "local": "a" * 40,
        "remote_tip": "b" * 40,
        "remote": "origin",
        "branch": "main",
        "state": "split",
        "reason": "merging them conflicts in README.md",
    }
    said = task_workspace.base_from_remote_sentence(note)
    assert said.startswith("Main is split")
    assert "aaaaaaaaaaaa" in said and "bbbbbbbbbbbb" in said and "README.md" in said
    assert "origin's main" in said
