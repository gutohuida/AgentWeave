"""The pull-request host is one interface (`the-pull-request-host-is-one-interface`).

FR-2 github-behaviour-unchanged (`-k gh_calls_identical`): one scripted github.com PR lifecycle --
open, update, CI pass and ready, merge, landing -- makes exactly the `gh` calls, in order, that
unchanged master code made. The list is `fixtures/gh_calls_github_com.json`, captured on master
before `pull_requests.py` was touched (D7); regenerate it only on unchanged code, with
`AW_CAPTURE_GH_CALLS=1`.

The harness is the PR-landing tests' own: real git against a local bare repository standing in for
GitHub's remote, the GitHub CLI answered by a fake at the subprocess seam (`_run_gh`). What varies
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
    monkeypatch.setattr(pull_requests, "_run_gh", github)
    monkeypatch.setattr(pull_requests, "github_repo", lambda root: "example/example")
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
