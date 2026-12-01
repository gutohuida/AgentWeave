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


# --- FR-4 host-setting ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reads_auto_for_an_existing_and_a_new_project_and_changes_to_github(
    app, auth_headers, bind_project_workspace, tmp_path
):
    """existing-project-reads-auto: the fixture's project and one created through the route both
    read `auto`; the setting changes to `github` and reads back. (Rows from before migration 0200
    are `test_migration_0200_adds_pr_host_reading_auto`.)"""
    await _repo(tmp_path, bind_project_workspace)
    read = await app.get(SETTINGS, headers=auth_headers)
    assert read.status_code == 200, read.text
    assert read.json()["pr_host"] == "auto"

    created = await app.post(
        "/api/v1/projects/create",
        json={"path": str(tmp_path / "fresh"), "name": "Fresh"},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    fresh = await app.get(f"/api/v1/projects/{created.json()['id']}/settings", headers=auth_headers)
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["pr_host"] == "auto"

    changed = await app.put(SETTINGS, json={"pr_host": "github"}, headers=auth_headers)
    assert changed.status_code == 200, changed.text
    assert (await app.get(SETTINGS, headers=auth_headers)).json()["pr_host"] == "github"
    assert (await _project()).pr_host == "github"


# --- FR-5 unknown-host-refused -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_host_is_refused_422_naming_the_allowed_values(
    app, auth_headers, bind_project_workspace, tmp_path
):
    await _repo(tmp_path, bind_project_workspace)
    refused = await app.put(SETTINGS, json={"pr_host": "gitlab"}, headers=auth_headers)
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "unknown_pr_host"
    assert detail["allowed"] == ["auto", "github"]
    assert (await app.get(SETTINGS, headers=auth_headers)).json()["pr_host"] == "auto"
    assert (await _project()).pr_host == "auto"


# --- FR-13 host-change-refused-while-open --------------------------------------------------------


async def _pr_build_row(build_id, **fields):
    from hub.db.engine import async_session_factory

    fields.setdefault("landing", "pull_request")
    async with async_session_factory() as session:
        session.add(
            Build(
                id=build_id,
                project_id="proj-test",
                document_id=f"spdoc-{build_id}",
                driver="hand",
                level="reviewed",
                **fields,
            )
        )
        await session.commit()


async def _set_build(build_id, **fields):
    from hub.db.engine import async_session_factory

    async with async_session_factory() as session:
        build = await session.get(Build, build_id)
        for name, value in fields.items():
            setattr(build, name, value)
        await session.commit()


@pytest.mark.asyncio
async def test_host_change_refused_while_open_then_accepted_once_merged(
    app, auth_headers, bind_project_workspace, tmp_path
):
    """change-refused-while-open: a stopped pull-request build whose PR is open blocks the change
    (409 naming it, the setting unchanged); once its PR is merged the same change is accepted. A
    running pull-request build with no PR yet blocks it too, and a direct build never does."""
    await _repo(tmp_path, bind_project_workspace)
    await _pr_build_row("build-open", state="stopped", pr_number=7, pr_state="ready")
    await _pr_build_row("build-direct", state="running", landing="main")

    refused = await app.put(SETTINGS, json={"pr_host": "github"}, headers=auth_headers)
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "pr_build_open"
    assert detail["builds"] == ["build-open"]
    assert "build-open" in detail["message"]
    assert (await app.get(SETTINGS, headers=auth_headers)).json()["pr_host"] == "auto"

    # Sending the value it already has is no change, and is not refused.
    same = await app.put(SETTINGS, json={"pr_host": "auto"}, headers=auth_headers)
    assert same.status_code == 200, same.text

    await _set_build("build-open", pr_state="merged")
    await _pr_build_row("build-running", state="running")
    refused = await app.put(SETTINGS, json={"pr_host": "github"}, headers=auth_headers)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["builds"] == ["build-running"]

    await _set_build("build-running", state="finished")
    accepted = await app.put(SETTINGS, json={"pr_host": "github"}, headers=auth_headers)
    assert accepted.status_code == 200, accepted.text
    assert (await app.get(SETTINGS, headers=auth_headers)).json()["pr_host"] == "github"
