"""The pull-request host is one interface (`the-pull-request-host-is-one-interface`).

FR-2 github-behaviour-unchanged (`-k gh_calls_identical`): one scripted github.com PR lifecycle --
open, update, CI pass and ready, merge, landing -- makes exactly the `gh` calls, in order, that
unchanged master code made. The list is `fixtures/gh_calls_github_com.json`, captured on master
before `pull_requests.py` was touched (D7); regenerate it only on unchanged code, with
`AW_CAPTURE_GH_CALLS=1`.

The harness is the PR-landing tests' own: real git against a local bare repository standing in for
GitHub's remote, the GitHub CLI answered by a fake at the subprocess seam (`pr_hosts.github._run_gh`). What varies
between runs -- commit shas, the build's branch name, the description's temporary file -- is
replaced by stable placeholders before the comparison; every other argument is compared as is.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from hub import pull_requests
from hub.pr_hosts import github as github_host

from .test_a_build_has_a_driver_a_level_and_its_people import (
    _tasks_by_key,
    author_headers,  # noqa: F401 -- a fixture
)
from .test_a_build_lands_as_one_pull_request_push import (
    _build_row,
    _latest,
    _pr_build,
    _status,
)
from .test_landing_finality import _merge_on_github
from .test_the_pr_s_ci_is_the_full_check_read import (
    CHECK,
    CIGitHub,
    _never,
    _push,
    _run,
    _settle,
    _stop_watches,
)

FIXTURE = Path(__file__).parent / "fixtures" / "gh_calls_github_com.json"
_SHA = re.compile(r"\b[0-9a-f]{40}\b")


def _normalised(calls, branch):
    """*calls* with each commit sha named by its order of first appearance, the build branch as
    `<build-branch>` and the description's temporary file as `<body-file>`."""
    shas: dict = {}

    def sha(found):
        return shas.setdefault(found.group(0), f"<sha-{len(shas) + 1}>")

    out = []
    for call in calls:
        args = []
        for n, arg in enumerate(call):
            if n and call[n - 1] == "--body-file":
                args.append("<body-file>")
                continue
            args.append(_SHA.sub(sha, str(arg).replace(branch, "<build-branch>")))
        out.append(args)
    return out


@pytest.mark.asyncio
async def test_gh_calls_identical_through_one_github_com_pr_lifecycle(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(pull_requests, "_sleep", _never)
    repo, bare, _, build_id = await _pr_build(
        app,
        auth_headers,
        author_headers,
        bind_project_workspace,
        tmp_path,
        monkeypatch,
        pr_ci_full_check=True,
        pr_ci_check_names=[CHECK],
        pr_ci_interval_minutes=2,
        pr_ci_cutoff_minutes=30,
    )
    github = CIGitHub()
    monkeypatch.setattr(github_host, "_run_gh", github)
    monkeypatch.setattr(github_host, "github_repo", lambda root, remote: "example/example")
    tasks = await _tasks_by_key()
    try:
        # Open: the first task's push opens a draft PR.
        await _push(repo, tasks["t1"], "a", 0)
        assert list(github.prs) == [1] and github.prs[1]["isDraft"] is True
        # Update: the second rewrites its description; CI on the head is still running.
        head = await _push(repo, tasks["t2"], "b", 1)
        github.runs[head] = [_run(CHECK)]
        await pull_requests.ask("proj-test", build_id)
        await _settle(watches=False)
        assert github.prs[1]["isDraft"] is True, "CI pending: still a draft"
        # CI pass: the next ask reads it passed and readies the PR.
        github.runs[head] = [_run(CHECK, "success")]
        await pull_requests.ask("proj-test", build_id)
        await _settle(watches=False)
        assert github.prs[1]["isDraft"] is False
        assert (await _build_row(build_id)).pr_state == pull_requests.READY
        # Merge on GitHub, then landing: the next ask finds it merged and lands every task.
        _merge_on_github(repo, bare, github, build_id)
        await pull_requests.ask("proj-test", build_id)
        await _settle(watches=False)
        assert (await _build_row(build_id)).pr_state == pull_requests.MERGED
        for task in tasks.values():
            assert (await _latest(task.id)).state == "landed", task.spec_task_key
            assert await _status(task.id) == "approved"
    finally:
        await _stop_watches()

    calls = _normalised(github.calls, pull_requests.build_branch_name(build_id))
    if os.environ.get("AW_CAPTURE_GH_CALLS") == "1":
        FIXTURE.parent.mkdir(exist_ok=True)
        FIXTURE.write_text(json.dumps(calls, indent=2) + "\n", encoding="utf-8")
    assert calls == json.loads(FIXTURE.read_text(encoding="utf-8"))


# --- FR-1 one-host-seam --------------------------------------------------------------------------

HUB_SOURCE = Path(pull_requests.__file__).parent
GITHUB_HOST = HUB_SOURCE / "pr_hosts" / "github.py"

#: The GitHub CLI resolved or run, a `gh api` call, and a GitHub API path.
_HOST_CLI = re.compile(
    r"""which\(\s*["']gh["']|\bgh_executable\b|\b_run_gh\b|\bgh\(\s*root,\s*["']api["']"""
    r"""|["']gh["'],\s*["']api["']|\bgh api\b|["'/]repos/"""
)


def test_only_hosts_run_a_host_cli():
    """Every place the Hub resolves or runs `gh`, or names a GitHub API path, is in the GitHub
    host; `builds.main_protection` and `pull_requests` reach GitHub only through the host."""
    import inspect

    from hub import builds

    hits = []
    for path in sorted(HUB_SOURCE.rglob("*.py")):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _HOST_CLI.search(line):
                hits.append((str(path), n, line.strip()))
    outside = [hit for hit in hits if hit[0] != str(GITHUB_HOST)]
    assert outside == [], outside
    assert any(hit[0] == str(GITHUB_HOST) for hit in hits), "the scan finds the host's own calls"

    module = Path(pull_requests.__file__).read_text(encoding="utf-8")
    for source in (inspect.getsource(builds.main_protection), module):
        assert not _HOST_CLI.search(source)


class FakeHost:
    """A pull-request host standing in for GitHub, recording each operation it is asked. Its PRs
    are kept in `gh pr view`'s shape, so `_merge_on_github` merges one."""

    key, name, cli = "fake", "Fake Host", "fakecli"

    def __init__(self) -> None:
        self.asked: list = []
        self.prs: dict = {}
        self.runs: dict = {}

    def recognises(self, url):
        return True

    def readiness(self, root, remote):
        self.asked.append(("readiness", remote))
        return None

    def sync_pr(self, root, remote, branch, main_branch, number, state, title, body, ready):
        self.asked.append(("sync_pr", remote, number, ready))
        if number is None:
            number = len(self.prs) + 1
            self.prs[number] = {"state": "OPEN", "isDraft": True, "mergeCommit": None}
        self.prs[number]["isDraft"] = not ready
        return {
            "number": number,
            "url": f"https://fake.example/o/r/pull/{number}",
            "state": pull_requests.READY if ready else pull_requests.DRAFT,
            "error": None,
        }

    def read_pr(self, root, remote, number):
        self.asked.append(("read_pr", remote, number))
        pr = self.prs[number]
        if pr["state"] == "MERGED":
            merged = pull_requests.MERGED
            return {"state": merged, "merge_commit": pr["mergeCommit"]["oid"], "error": None}
        open_state = pull_requests.DRAFT if pr["isDraft"] else pull_requests.READY
        return {"state": open_state, "merge_commit": None, "error": None}

    def required_checks(self, root, remote, branch):
        self.asked.append(("required_checks", remote, branch))
        return pull_requests.RequiredChecks([])

    def commit_checks(self, root, remote, ref):
        self.asked.append(("commit_checks", remote, ref))
        return pull_requests.CommitChecks(list(self.runs.get(ref, [])))

    def main_protection(self, root, remote, branch):
        self.asked.append(("main_protection", remote, branch))
        return "the fake host requires a pull request for every change"


@pytest.mark.asyncio
async def test_a_fake_host_sees_every_call_and_no_gh_runs(
    app, auth_headers, author_headers, bind_project_workspace, tmp_path, monkeypatch  # noqa: F811
):
    from hub import builds, pr_hosts

    monkeypatch.setattr(pull_requests, "_sleep", _never)
    repo, bare, _, build_id = await _pr_build(
        app,
        auth_headers,
        author_headers,
        bind_project_workspace,
        tmp_path,
        monkeypatch,
        pr_ci_full_check=True,
        pr_ci_check_names=[CHECK],
        pr_ci_interval_minutes=2,
        pr_ci_cutoff_minutes=30,
    )
    # The fake is registered in place of GitHub, and `auto` selects it as it would any host.
    fake = FakeHost()
    monkeypatch.setattr(pr_hosts, "select", pr_hosts.base.select)
    monkeypatch.setattr(pr_hosts.base, "HOSTS", (fake,))
    ran_gh: list = []
    monkeypatch.setattr(github_host, "_run_gh", lambda root, args: ran_gh.append(args))
    monkeypatch.setattr(github_host, "gh_logged_in", lambda gh: ran_gh.append(["auth"]))
    tasks = await _tasks_by_key()

    def check(name, bucket="pending"):
        return {"name": name, "bucket": bucket, "url": None}

    try:
        # The first push opens the PR on the host; the second updates it.
        await _push(repo, tasks["t1"], "a", 0)
        assert ("sync_pr", "origin", None, False) in fake.asked
        head = await _push(repo, tasks["t2"], "b", 1)
        assert ("sync_pr", "origin", 1, False) in fake.asked
        # CI pending, then passed: read on the host, and the PR readied there.
        fake.runs[head] = [check(CHECK)]
        await pull_requests.ask("proj-test", build_id)
        await _settle(watches=False)
        assert ("read_pr", "origin", 1) in fake.asked
        assert ("required_checks", "origin", "main") in fake.asked
        assert ("commit_checks", "origin", head) in fake.asked
        assert fake.prs[1]["isDraft"] is True
        fake.runs[head] = [check(CHECK, "pass")]
        await pull_requests.ask("proj-test", build_id)
        await _settle(watches=False)
        assert ("sync_pr", "origin", 1, True) in fake.asked
        assert (await _build_row(build_id)).pr_state == pull_requests.READY
        # Merged on the host: the next ask lands every task.
        _merge_on_github(repo, bare, fake, build_id)
        await pull_requests.ask("proj-test", build_id)
        await _settle(watches=False)
        assert (await _build_row(build_id)).pr_state == pull_requests.MERGED
        for task in tasks.values():
            assert (await _latest(task.id)).state == "landed", task.spec_task_key
    finally:
        await _stop_watches()

    # A direct landing asks the host about main's protection.
    assert builds.main_protection(repo, "main") == fake.main_protection(repo, "origin", "main")
    assert ("main_protection", "origin", "main") in fake.asked
    assert {op[0] for op in fake.asked} >= {
        "sync_pr",
        "read_pr",
        "required_checks",
        "commit_checks",
        "main_protection",
    }
    assert ran_gh == [], "no gh subprocess"


# --- FR-6 auto-detects-from-remote ---------------------------------------------------------------


def test_auto_prefers_origin_then_git_order(tmp_path):
    from hub import pr_hosts

    from .test_task_integration import git, make_repo

    elsewhere = tmp_path / "origin-elsewhere"
    elsewhere.mkdir()
    make_repo(elsewhere)
    git(elsewhere, "remote", "add", "origin", "https://gitlab.com/o/r.git")
    git(elsewhere, "remote", "add", "upstream", "https://github.com/o/r.git")
    selected = pr_hosts.select(elsewhere, "auto")
    assert isinstance(selected, pr_hosts.Selected)
    found = (selected.host.key, selected.remote, selected.hostname)
    assert found == ("github", "upstream", "github.com")

    both = tmp_path / "both-on-github"
    both.mkdir()
    make_repo(both)
    git(both, "remote", "add", "aaa", "git@github.com:a/a.git")
    git(both, "remote", "add", "origin", "git@github.com:o/r.git")
    selected = pr_hosts.select(both, "auto")
    assert isinstance(selected, pr_hosts.Selected)
    assert (selected.host.key, selected.remote) == ("github", "origin")


# --- FR-9 cli-allowlist-per-host -----------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        ["pr", "merge", "1"],
        ["pr", "edit", "1", "--base", "x"],
        ["pr", "ready", "1", "--draft"],
        ["api", "-X", "POST", "repos/o/r/pulls"],
    ],
)
def test_allowlist_refuses_before_any_subprocess(call, monkeypatch):
    ran: list = []
    monkeypatch.setattr(github_host, "_run_gh", lambda root, args: ran.append(args))
    with pytest.raises(github_host.RefusedGitHubCallError):
        github_host.gh(Path("."), *call)
    assert ran == []


def test_allowlist_still_allows_every_call_master_made():
    """Every call of the golden lifecycle, and the reads of a direct landing's protection check,
    pass the GitHub host's allowlist, which is master's set."""
    golden = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert golden
    for call in golden:
        github_host.check_gh_call([re.sub(r"<sha-\d+>", "a" * 40, arg) for arg in call])
    for path in (
        "repos/o/r/branches/main",
        "repos/o/r/rules/branches/main",
        "repos/o/r/branches/main/protection",
        "repos/o/r/commits/abc/check-runs?per_page=100",
        "repos/o/r/commits/abc/status?per_page=100&page=2",
    ):
        github_host.check_gh_call(["api", path])
    assert (
        frozenset({("pr", "create"), ("pr", "edit"), ("pr", "ready"), ("pr", "view")})
        == github_host.GH_ALLOWED
    )


# --- FR-10 no-host-token -------------------------------------------------------------------------

_TOKENISH = re.compile(r"token|secret|password|credential|\bpat\b", re.IGNORECASE)
#: The one setting naming tokens: the project's budget of *model* tokens, not a host's.
_MODEL_TOKENS = {"token_budget"}


def test_no_token_anywhere_in_settings_or_host_calls(tmp_path, monkeypatch):
    import subprocess

    from hub.api.v1.projects import ProjectSettings
    from hub.db.models import Project

    fields = set(ProjectSettings.model_fields) | {c.name for c in Project.__table__.columns}
    assert {name for name in fields if _TOKENISH.search(name)} <= _MODEL_TOKENS

    for path in sorted((HUB_SOURCE / "pr_hosts").glob("*.py")):
        source = path.read_text(encoding="utf-8")
        assert not re.search(r"--(?:with-)?token|GH_TOKEN|GITHUB_TOKEN|GH_ENTERPRISE_TOKEN", source)

    # The environment `gh` runs with adds only the no-prompt and no-update-notice switches.
    seen: dict = {}

    def run(argv, **kwargs):
        seen.update(argv=argv, env=kwargs.get("env"))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(github_host, "gh_executable", lambda: "gh")
    monkeypatch.setattr(github_host.traces, "run", run)
    github_host._run_gh(tmp_path, ["pr", "view", "1"])
    added = {k: v for k, v in seen["env"].items() if os.environ.get(k) != v}
    assert added == {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    assert not any(_TOKENISH.search(str(arg)) for arg in seen["argv"])


# --- FR-7 explicit-host --------------------------------------------------------------------------


def _ssh_resolving(monkeypatch, answers):
    """`ssh -G <alias>` answering `hostname <answers[alias]>`; records each alias asked."""
    import subprocess

    from hub.pr_hosts import base

    asked: list = []

    def ssh_g(alias):
        asked.append(alias)
        out = f"user git\nhostname {answers.get(alias, alias)}\nport 22\n"
        return subprocess.CompletedProcess(["ssh", "-G", alias], 0, out, "")

    monkeypatch.setattr(base, "_ssh_g", ssh_g)
    return asked


def _recording_gh(monkeypatch, answers=None):
    """`gh` on PATH and signed in; every `auth status` argv and every allowed call recorded, each
    call answered by the first *answers* prefix its words start with."""
    import subprocess

    from hub import traces

    auth: list = []
    calls: list = []
    real_run = traces.run

    def run(argv, **kwargs):
        if argv[:1] == ["gh"]:
            auth.append(list(argv[1:]))
            return subprocess.CompletedProcess(argv, 0, "", "")
        return real_run(argv, **kwargs)

    def run_gh(root, args):
        calls.append(list(args))
        for prefix, out in (answers or {}).items():
            if " ".join(args).startswith(prefix):
                return subprocess.CompletedProcess(args, 0, out, "")
        return subprocess.CompletedProcess(args, 0, "{}", "")

    monkeypatch.setattr(github_host, "gh_executable", lambda: "gh")
    monkeypatch.setattr(github_host.traces, "run", run)
    monkeypatch.setattr(github_host, "_run_gh", run_gh)
    return auth, calls


def _repo_with_origin(tmp_path, url):
    from .test_task_integration import git, make_repo

    repo = tmp_path / "repo"
    repo.mkdir()
    make_repo(repo)
    git(repo, "remote", "add", "origin", url)
    return repo


def test_enterprise_hostname_addresses_readiness_and_every_gh_call(tmp_path, monkeypatch):
    from hub import pr_hosts

    repo = _repo_with_origin(tmp_path, "git@ghe.example.com:o/r.git")
    _ssh_resolving(monkeypatch, {})
    view = json.dumps({"state": "OPEN", "isDraft": True, "mergeCommit": None})
    auth, calls = _recording_gh(monkeypatch, {"pr view": view, "api": "[]"})

    # On `auto` the remote is no GitHub remote.
    refused = pr_hosts.readiness(repo, "auto")
    assert refused is not None and refused.code == pr_hosts.NO_HOST_REMOTE
    assert auth == [] and calls == []

    selected = pr_hosts.select(repo, "github")
    assert isinstance(selected, pr_hosts.Selected)
    found = (selected.host.key, selected.remote, selected.hostname)
    assert found == ("github", "origin", "ghe.example.com")
    assert pr_hosts.readiness(repo, "github") is None
    assert auth == [["auth", "status", "--hostname", "ghe.example.com"]]

    # The build reads its PR, and CI's checks on main and on its head.
    assert pull_requests.read_pr(repo, 7, "github")["state"] == pull_requests.DRAFT
    pull_requests.read_ci(repo, "main", "a" * 40, ["ci"], "github")
    assert calls[0] == [
        "pr",
        "view",
        "7",
        "--json",
        "state,isDraft,mergeCommit",
        "--repo",
        "ghe.example.com/o/r",
    ]
    api = [call for call in calls if call[0] == "api"]
    assert api and all(call[-2:] == ["--hostname", "ghe.example.com"] for call in api), api
    assert all(call[1].startswith("repos/o/r/") for call in api), api

    # And a PR updated there names the enterprise repository.
    calls.clear()
    github_host.sync_pr(repo, "origin", "aw/b", "main", 7, "draft", "t", "b", True)
    assert [call[:2] for call in calls] == [["pr", "edit"], ["pr", "ready"]]
    assert all(call[-2:] == ["--repo", "ghe.example.com/o/r"] for call in calls), calls


def test_ssh_alias_resolved_to_its_hostname(tmp_path, monkeypatch):
    from hub import pr_hosts

    repo = _repo_with_origin(tmp_path, "git@gh-alias:o/r.git")
    asked = _ssh_resolving(monkeypatch, {"gh-alias": "github.com"})
    view = json.dumps({"state": "OPEN", "isDraft": False, "mergeCommit": None})
    auth, calls = _recording_gh(monkeypatch, {"pr view": view})

    selected = pr_hosts.select(repo, "github")
    assert isinstance(selected, pr_hosts.Selected)
    assert selected.hostname == "github.com"
    assert pr_hosts.readiness(repo, "github") is None
    assert auth == [["auth", "status", "--hostname", "github.com"]]
    assert "gh-alias" in asked
    # On github.com the call is argument-identical to an `auto` project's (FR-2).
    assert pull_requests.read_pr(repo, 3, "github")["state"] == pull_requests.READY
    assert calls == [["pr", "view", "3", "--json", "state,isDraft,mergeCommit"]]

    # Recomputed on every use (D3): an edited ssh config is seen at the next call.
    _ssh_resolving(monkeypatch, {"gh-alias": "ghe.example.com"})
    auth.clear()
    assert pr_hosts.readiness(repo, "github") is None
    assert auth == [["auth", "status", "--hostname", "ghe.example.com"]]


def test_explicit_github_takes_origin_else_the_first_remote(tmp_path):
    from hub import pr_hosts

    from .test_task_integration import git, make_repo

    repo = tmp_path / "repo"
    repo.mkdir()
    make_repo(repo)
    assert pr_hosts.select(repo, "github").code == pr_hosts.NO_HOST_REMOTE
    git(repo, "remote", "add", "zzz", "https://ghe.example.com/z/z.git")
    assert pr_hosts.select(repo, "github").remote == "zzz"
    git(repo, "remote", "add", "origin", "https://ghe.example.com/o/r.git")
    selected = pr_hosts.select(repo, "github")
    assert (selected.remote, selected.hostname) == ("origin", "ghe.example.com")


@pytest.mark.parametrize(
    "call",
    [
        ["api", "repos/o/r/branches/main", "--hostname", "github.com"],
        ["api", "repos/o/r/branches/main", "--hostname", "-x"],
        ["api", "-X", "POST", "repos/o/r/pulls", "--hostname", "ghe.example.com"],
        ["pr", "view", "1", "--repo", "github.com/o/r"],
        ["pr", "view", "1", "--repo", "ghe.example.com/o"],
        ["pr", "merge", "1", "--repo", "ghe.example.com/o/r"],
        ["pr", "ready", "1", "--draft", "--repo", "ghe.example.com/o/r"],
        ["pr", "edit", "1", "--base", "x", "--repo", "ghe.example.com/o/r"],
    ],
)
def test_allowlist_widened_only_by_hostname_and_repo_elsewhere(call):
    with pytest.raises(github_host.RefusedGitHubCallError):
        github_host.check_gh_call(call)


def test_allowlist_accepts_hostname_and_repo_for_another_host():
    github_host.check_gh_call(["api", "repos/o/r/rules/branches/main", "--hostname", "ghe.io"])
    github_host.check_gh_call(["pr", "ready", "4", "--undo", "--repo", "ghe.io/o/r"])
    github_host.check_gh_call(["pr", "view", "4", "--json", "state", "--repo", "ghe.io/o/r"])
