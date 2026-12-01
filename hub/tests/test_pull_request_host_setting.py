"""The pull-request host's readiness and setting (`the-pull-request-host-is-one-interface`).

FR-8 readiness-names-host-and-tool (`-k readiness_codes`): with no GitHub remote, no `gh` on PATH,
and `gh` not signed in, in turn, turning PR landing on and starting a pull-request build are both
refused with the host-neutral code for that cause, in that order of checking, each detail naming
the host and its CLI. The CLI is the real `shutil.which` lookup over a PATH holding only git and,
where a case wants one, a stub `gh` answering `auth status` with an exit code.
"""

from __future__ import annotations

import os

import pytest

from hub import pr_hosts
from hub.db.models import Build

from .test_a_build_has_a_driver_a_level_and_its_people import (
    _approved,
    _build,
    _document,
    _roster_rows,
    _rows,
    author_headers,  # noqa: F401 -- a fixture
)
from .test_a_build_lands_as_one_pull_request import (
    SETTINGS,
    _only_git_on_path,
    _project,
    _repo,
    _set_pr_landing,
)

# Each cause, in readiness's order of checking: the remote URL (None: no remote), and the stub
# `gh`'s exit (None: no `gh` on PATH). Every later cause also has the earlier ones fixed.
CAUSES = [
    ("no_host_remote", "C:/somewhere/bare.git", 0),
    ("host_cli_missing", "https://github.com/example/example.git", None),
    ("host_cli_not_signed_in", "https://github.com/example/example.git", 1),
]


def _names_github_and_gh(detail):
    assert detail["host"] == "github" and detail["cli"] == "gh", detail
    assert "GitHub" in detail["message"] and "gh" in detail["message"], detail
    assert not detail["code"].startswith("no_github") and "github" not in detail["code"]


@pytest.mark.asyncio
@pytest.mark.parametrize("code,remote_url,gh_exit", CAUSES, ids=[cause[0] for cause in CAUSES])
async def test_readiness_codes_are_host_neutral_at_the_switch_and_at_build_start(
    app,
    auth_headers,
    author_headers,  # noqa: F811
    bind_project_workspace,
    tmp_path,
    monkeypatch,
    code,
    remote_url,
    gh_exit,
):
    await _repo(tmp_path, bind_project_workspace, remote_url=remote_url)
    _only_git_on_path(monkeypatch, tmp_path, gh_exit=gh_exit)

    # The PR landing switch.
    refused = await app.put(SETTINGS, json={"pr_landing": True}, headers=auth_headers)
    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == code
    _names_github_and_gh(detail)
    assert (await _project()).pr_landing is False

    # Starting a pull-request build, with the switch on from before the cause appeared.
    await _set_pr_landing(True)
    await _roster_rows("dev", "qa")
    await _approved(app, auth_headers, author_headers, _document())
    refused = await _build(app, auth_headers, driver="hand", landing="pull_request")
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == code
    _names_github_and_gh(detail)
    assert await _rows(Build) == []


def test_readiness_codes_are_checked_in_order(tmp_path, monkeypatch):
    """Readiness names the first missing piece: no remote outranks a missing CLI, which outranks a
    CLI not signed in."""
    from .test_task_integration import git, make_repo

    repo = tmp_path / "repo"
    repo.mkdir()
    make_repo(repo)
    paths = {}
    for name, gh_exit in (("missing", None), ("signed-out", 1), ("signed-in", 0)):
        (tmp_path / name).mkdir()
        _only_git_on_path(monkeypatch, tmp_path / name, gh_exit=gh_exit)
        paths[name] = os.environ["PATH"]

    monkeypatch.setenv("PATH", paths["missing"])
    assert pr_hosts.readiness(repo).code == pr_hosts.NO_HOST_REMOTE
    git(repo, "remote", "add", "origin", "https://github.com/example/example.git")
    assert pr_hosts.readiness(repo).code == pr_hosts.HOST_CLI_MISSING
    monkeypatch.setenv("PATH", paths["signed-out"])
    assert pr_hosts.readiness(repo).code == pr_hosts.HOST_CLI_NOT_SIGNED_IN
    monkeypatch.setenv("PATH", paths["signed-in"])
    assert pr_hosts.readiness(repo) is None
