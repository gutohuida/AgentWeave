"""A build that lands as one GitHub pull request (`a-build-lands-as-one-pull-request`).

This module is the Hub's only client of a code host, and it talks to GitHub through the user's own
GitHub CLI login (`gh`), never a token of its own.

**Readiness** (FR-2): PR landing is refused, when it is turned on and when a build landing as a pull
request starts, unless the project directory has a GitHub remote, the GitHub CLI is installed and it
is logged in. It is found at the start, not at the first approved task after hours of work.

**Pushing** (task `push`): the landing queue hands a PR build's approved task here (`land`) instead
of merging it into main. GitHub's main is fetched and merged into the build branch when it moved
(FR-8: a conflict sends the task back as a merge conflict); the task's work is merged on with
plumbing (`landing_queue.build_chain`); the project's landing-phase checks run on that tree as a
batch of one, judged against the known-failing list (FR-3); only a pass is pushed. With the PR's
CI as the full check (`the-pr-s-ci-is-the-full-check`, FR-2) no landing-phase check runs here:
the task is pushed and CI on the PR's head decides instead. The push always
carries a lease on the commit the Hub last pushed, so a branch someone else pushed to is never
replaced (FR-7). With the single-commit setting the pushed commit is one commit on GitHub's main
holding the whole build's tree. The first push opens a draft PR against the project's main branch
(FR-4); every push and every draft or ready change rewrites its title and description (FR-6); it is
readied once every task of the build is pushed and returned to draft when one is sent back (FR-5).

**What it may ask of GitHub** (FR-12): `git push` of the build branch, and through the CLI only the
commands in `GH_ALLOWED` -- `gh` is called through `gh` alone, which refuses anything else, so the
Hub cannot merge a PR, approve it, change its base or touch branch protection.

**The PR's CI is the full check** (`the-pr-s-ci-is-the-full-check`, task `settings`): the checks
that count for a PR are those GitHub marks required on its base branch, else the project's list of
check names (FR-3, `counted_checks`). The required ones are read with two plain `gh api` GETs, the
branch and the rules that apply to it, and `gh` allows no other `gh api` call (`required_checks`)
but two GETs of one commit's check runs and status (`commit_checks`).

Task `read-ci`: with the setting on, each push records CI pending on the commit it pushed
(`ci_pushed`); only the PR's head decides (FR-4), and a result on a commit a later push replaced
is marked superseded. While the head's counted checks are pending the Hub asks at the project's
interval up to its cutoff (`watch_ci`, FR-5), besides slice 1's actions (`ask`). A failing counted
check is compared with the same check on main's latest commit (`read_ci`, FR-11): when every
failing one fails there too nothing is sent back, else the latest task pushed is.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from . import main_sync, traces

if TYPE_CHECKING:
    from . import generated_files

logger = logging.getLogger(__name__)

#: The project setting that has to be on for a build to land as a pull request (FR-1), as the
#: settings route names it.
SETTING = "pr_landing"

#: How long one GitHub CLI or git call of the readiness check may take.
CHECK_TIMEOUT_SECONDS = 20

NO_GITHUB_REMOTE = "no_github_remote"
NO_GITHUB_CLI = "no_github_cli"
GITHUB_CLI_NOT_LOGGED_IN = "github_cli_not_logged_in"

# `https://github.com/o/r(.git)`, `git@github.com:o/r.git`, `ssh://git@github.com/o/r.git`.
_GITHUB_URL = re.compile(r"^(?:https?://(?:[^@/]+@)?|ssh://(?:[^@/]+@)?|[^@/]+@)github\.com[:/]")


@dataclass(frozen=True)
class Problem:
    """Why PR landing cannot be used in a project: one of the three things it needs is missing."""

    code: str
    message: str


def is_github_url(url: str) -> bool:
    return bool(_GITHUB_URL.match((url or "").strip()))


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return traces.run(
        ["git", *args],
        ok_codes=(0, 1, 2, 128),
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=CHECK_TIMEOUT_SECONDS,
    )


def github_remote(root: Path) -> Optional[str]:
    """The name of the project directory's GitHub remote, `origin` first when it is one; None when
    no remote points at GitHub (or the directory is not a repository)."""
    try:
        listed = _git(root, "remote")
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    names: List[str] = [line.strip() for line in (listed.stdout or "").splitlines() if line.strip()]
    names.sort(key=lambda name: name != "origin")
    for name in names:
        try:
            url = _git(root, "remote", "get-url", name)
        except (OSError, subprocess.SubprocessError):
            continue
        if url.returncode == 0 and is_github_url(url.stdout or ""):
            return name
    return None


def gh_executable() -> Optional[str]:
    """The GitHub CLI on the Hub's PATH, or None."""
    return shutil.which("gh")


def gh_logged_in(gh: str) -> bool:
    """Whether the GitHub CLI holds a login for github.com (`gh auth status` exits 0)."""
    try:
        answered = traces.run(
            [gh, "auth", "status", "--hostname", "github.com"],
            ok_codes=(0, 1),
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return answered.returncode == 0


def readiness_problem(root: Path) -> Optional[Problem]:
    """What stops a build landing as a pull request from this project directory, or None when it
    can: a GitHub remote, the GitHub CLI installed, and logged in, checked in that order (FR-2).
    Runs git and the CLI, so it is called off the event loop (`blocking.run`)."""
    if github_remote(root) is None:
        return Problem(
            NO_GITHUB_REMOTE,
            f"the project directory {root} has no GitHub remote: PR landing pushes the build "
            "branch to GitHub, so a remote pointing at github.com has to exist first",
        )
    gh = gh_executable()
    if gh is None:
        return Problem(
            NO_GITHUB_CLI,
            "the GitHub CLI (gh) is not installed, or not on the Hub's PATH: PR landing opens "
            "and updates the pull request through it",
        )
    if not gh_logged_in(gh):
        return Problem(
            GITHUB_CLI_NOT_LOGGED_IN,
            "the GitHub CLI is not logged in to github.com: run `gh auth login`, since PR landing "
            "uses your own login",
        )
    return None


# --- the GitHub CLI calls the Hub may make (FR-12) -----------------------------------------------

#: The only `gh` subcommands the Hub issues: open, edit, ready (or return to draft) and read its PR.
#: Merging, reviewing, closing, `gh api` and anything touching branch protection are not here, and
#: `gh` refuses them before anything runs.
GH_ALLOWED = frozenset({("pr", "create"), ("pr", "edit"), ("pr", "ready"), ("pr", "view")})

#: The only `gh api` calls the Hub makes: a GET, with no other argument, of a branch or of the rules
#: that apply to it, to learn its required status checks (`required_checks`). Anything else naming
#: branch protection is refused, even as a read.
_API_READ = re.compile(r"^repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:rules/)?branches/[^\s?#]+$")
#: ... and a GET of one branch's classic protection, nothing below it, to learn whether it requires
#: pull requests (`builds.main_protection`, `local-and-github-main-stay-in-sync` FR-5): a read,
#: which the Hub's promise never to change protection (FR-12) leaves open.
_PROTECTION_READ = re.compile(
    r"^repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/branches/(?P<branch>[^\s?#]+)/protection$"
)
#: ... and a GET of the check runs or the combined status of one commit (a SHA, or a branch for its
#: latest commit), to read CI's result there (`commit_checks`), one page of 100 at a time (F1146).
_COMMIT_READ = re.compile(
    r"^repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/commits/[^\s?#]+/(?:check-runs|status)"
    r"\?per_page=100(?:&page=[1-9][0-9]?)?$"
)
#: The most pages `commit_checks` reads of either list: 2,000 entries, past any real CI.
COMMIT_READ_MAX_PAGES = 20

#: How long one push, fetch or GitHub CLI call of a landing may take.
NETWORK_TIMEOUT_SECONDS = 180

#: The build branch, on the project directory and on GitHub.
BRANCH_PREFIX = "agentweave/build/"

#: A pull request build's landing that was pushed to the build branch: the work is on the PR, and
#: lands on main only when the PR is merged on GitHub.
PUSHED = "pushed"

#: Why a pull request build's landing ended with nothing pushed because approval named no commit
#: of the task's work: the task is done, as a direct build's `NOTHING_TO_MERGE` is
#: (`a-pull-request-build-lands-every-task-without-hand-repairs-and-says-truthfully-what-landed`,
#: FR-7; `landing_queue.nothing_to_land`).
NOTHING_TO_PUSH = "approval named no commit of the task's work, so there is nothing to land"

DRAFT = "draft"
READY = "ready"


class RefusedGitHubCallError(ValueError):
    """A `gh` call outside `GH_ALLOWED`, or one that would change the PR's base (FR-12)."""


def check_gh_call(args: Sequence[str]) -> None:
    """Refuse any `gh` call the Hub must never make (FR-12). Raises `RefusedGitHubCallError`."""
    words = tuple(args[:2])
    if words[:1] == ("api",) and len(args) == 2:
        path = str(args[1])
        readable = _API_READ.match(path) or _COMMIT_READ.match(path)
        if readable and "protection" not in path.lower().split("/"):
            return
        guarded = _PROTECTION_READ.match(path)
        if guarded and "protection" not in guarded.group("branch").lower().split("/"):
            return
        raise RefusedGitHubCallError(f"the Hub never runs `gh api {path}`")
    if words not in GH_ALLOWED:
        raise RefusedGitHubCallError(f"the Hub never runs `gh {' '.join(args[:2])}`")
    rest = list(args[2:])
    if words == ("pr", "edit") and any(
        arg in ("--base", "-B") or arg.startswith("--base=") for arg in rest
    ):
        raise RefusedGitHubCallError("the Hub never changes a pull request's base branch")
    if words == ("pr", "ready") and any(arg.startswith("-") and arg != "--undo" for arg in rest):
        raise RefusedGitHubCallError("`gh pr ready` takes only `--undo` from the Hub")


def _run_gh(root: Path, args: List[str]) -> subprocess.CompletedProcess:
    """Run the GitHub CLI (a seam: tests answer for GitHub here)."""
    exe = gh_executable()
    if exe is None:
        raise OSError("the GitHub CLI (gh) is not installed, or not on the Hub's PATH")
    return traces.run(
        [exe, *args],
        ok_codes=(0, 1),
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=NETWORK_TIMEOUT_SECONDS,
        env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"},
    )


def gh(root: Path, *args: str) -> subprocess.CompletedProcess:
    """Every GitHub CLI call the Hub makes goes through here, and only an allowed one runs."""
    check_gh_call(args)
    try:
        return _run_gh(root, list(args))
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(args, 1, "", f"{type(exc).__name__}: {exc}")


def _gh_error(result: subprocess.CompletedProcess) -> str:
    said = ((result.stderr or "") + (result.stdout or "")).strip()[:2000]
    return said or f"gh exited {result.returncode}"


# --- the checks that count (`the-pr-s-ci-is-the-full-check`, FR-3) -------------------------------

#: The project setting 'the PR's CI is the full check', as the settings route names it.
CI_SETTING = "pr_ci_full_check"
#: The project's own list of the check names that count when GitHub marks none required.
CI_CHECK_NAMES = "pr_ci_check_names"

#: Refused: the setting, or a PR build with it on, where nothing would be waited for (FR-3).
NOTHING_TO_WAIT_FOR = "nothing_to_wait_for"

#: A counted check's state, and CI's as a whole on a commit (`judge`).
CHECK_PENDING = "pending"
CHECK_PASSED = "passed"
CHECK_FAILED = "failed"

# `gh pr checks --json bucket` (and `judge`'s input): which buckets are a pass, and which a failure.
# A skipped check is GitHub's own pass for a required check; a cancelled one did not pass.
_PASSING_BUCKETS = frozenset({"pass", "skipping"})
_FAILING_BUCKETS = frozenset({"fail", "cancel"})

_REPO_IN_URL = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")


@dataclass(frozen=True)
class RequiredChecks:
    """The status checks GitHub marks required on a branch, and why they could not be read, if
    they could not (`error`; `names` is then whatever the readable half answered)."""

    names: List[str]
    error: Optional[str] = None


def github_repo(root: Path) -> Optional[str]:
    """`owner/repo` of the project directory's GitHub remote, or None."""
    name = github_remote(root)
    if name is None:
        return None
    try:
        url = _git(root, "remote", "get-url", name)
    except (OSError, subprocess.SubprocessError):
        return None
    found = _REPO_IN_URL.search((url.stdout or "").strip())
    return f"{found.group(1)}/{found.group(2)}" if found else None


def _json_of(result: subprocess.CompletedProcess) -> Any:
    return json.loads(result.stdout or "null")


def required_checks(root: Path, branch: str) -> RequiredChecks:
    """The status checks GitHub marks required on *branch*: branch protection's, as the branch
    reads them, and those of every ruleset that applies to it. Two `gh api` GETs; runs the CLI, so
    it is called off the event loop."""
    repo = github_repo(root)
    if repo is None:
        return RequiredChecks([], "the project directory has no GitHub remote")
    quoted = quote(branch, safe="/")
    names: List[str] = []
    errors: List[str] = []

    branch_read = gh(root, "api", f"repos/{repo}/branches/{quoted}")
    if branch_read.returncode == 0:
        try:
            guarded = (_json_of(branch_read) or {}).get("protection") or {}
            status = guarded.get("required_status_checks") or {} if guarded.get("enabled") else {}
            names.extend(str(c) for c in status.get("contexts") or [])
            names.extend(
                str(c.get("context")) for c in status.get("checks") or [] if c.get("context")
            )
        except (ValueError, AttributeError) as exc:
            errors.append(f"the branch {branch} could not be read: {exc}")
    else:
        errors.append(f"the branch {branch} could not be read: {_gh_error(branch_read)}")

    rules_read = gh(root, "api", f"repos/{repo}/rules/branches/{quoted}")
    if rules_read.returncode == 0:
        try:
            for rule in _json_of(rules_read) or []:
                if rule.get("type") != "required_status_checks":
                    continue
                for c in (rule.get("parameters") or {}).get("required_status_checks") or []:
                    if c.get("context"):
                        names.append(str(c["context"]))
        except (ValueError, AttributeError) as exc:
            errors.append(f"the rules of {branch} could not be read: {exc}")
    else:
        errors.append(f"the rules of {branch} could not be read: {_gh_error(rules_read)}")

    return RequiredChecks(list(dict.fromkeys(names)), "; ".join(errors) or None)


def counted_checks(required: RequiredChecks, listed: Sequence[str]) -> List[str]:
    """The checks that count for a PR (FR-3): the required ones, else the project's list -- which is
    also what counts when the required ones could not be read at all."""
    if required.names:
        return list(required.names)
    return [name for name in dict.fromkeys(listed) if name]


def nothing_to_wait_for(
    required: RequiredChecks, listed: Sequence[str], branch: str
) -> Optional[str]:
    """Why nothing would be waited for -- GitHub marks no check required on *branch* and the
    project lists none -- naming both; None when some check counts (FR-3)."""
    if counted_checks(required, listed):
        return None
    github = (
        f"the Hub could not read which checks GitHub requires on {branch} ({required.error})"
        if required.error and not required.names
        else f"GitHub marks no status check required on {branch}"
    )
    return (
        f"{github}, and the project lists no check names ({CI_CHECK_NAMES}), so there would be no "
        "CI result to wait for: mark a check required on GitHub, or list the names of the checks "
        "that count"
    )


def wait_problem(root: Path, branch: Optional[str], listed: Sequence[str]) -> Optional[str]:
    """Why a project with the CI setting on would have nothing to wait for (`nothing_to_wait_for`),
    or None. A non-empty list is enough without asking GitHub; otherwise GitHub's required checks on
    *branch* are read, so this runs the CLI and is called off the event loop."""
    if counted_checks(RequiredChecks([]), listed):
        return None
    if not branch:
        return nothing_to_wait_for(
            RequiredChecks([], "the project has no main branch set"), listed, "main"
        )
    return nothing_to_wait_for(required_checks(root, branch), listed, branch)


def judge(counted: Sequence[str], results: Sequence[Dict[str, Any]]) -> str:
    """CI's state on a commit from the counted checks alone (FR-3): failed when any counted check
    failed, passed when every one passed, pending otherwise (one still running, or not reported).
    *results* are GitHub's checks on the commit, each `{name, bucket}`; a check not counted decides
    nothing, whatever its result."""
    buckets: Dict[str, str] = {}
    for result in results:
        buckets.setdefault(str(result.get("name")), str(result.get("bucket") or "pending").lower())
    states = [buckets.get(name, "pending") for name in counted]
    if any(state in _FAILING_BUCKETS for state in states):
        return CHECK_FAILED
    if states and all(state in _PASSING_BUCKETS for state in states):
        return CHECK_PASSED
    return CHECK_PENDING


# --- CI's result on a commit (FR-4, FR-11) -------------------------------------------------------

#: CI's state on the build beyond `judge`'s three: every failing counted check also fails on main's
#: latest commit (FR-11), a later push replaced the commit it was read on (FR-4), and the cutoff
#: passed with a counted check still unconcluded (FR-5).
CI_FAILING_ON_MAIN = "failing_on_main"
CI_SUPERSEDED = "superseded"
CI_NOT_FINISHED = "not_finished"

#: A failing counted check's result on main's latest commit (FR-11): failed there too, passed
#: there, or no concluded result (pending, never run there, or unreadable).
ON_MAIN_FAILED = "failed"
ON_MAIN_PASSED = "passed"
ON_MAIN_NONE = "none"

# A check run's conclusion, and a commit status's state, as `judge`'s buckets.
_RUN_BUCKETS = {
    "success": "pass",
    "neutral": "pass",
    "skipped": "skipping",
    "failure": "fail",
    "timed_out": "fail",
    "action_required": "fail",
    "startup_failure": "fail",
    "cancelled": "cancel",
}
_STATUS_BUCKETS = {"success": "pass", "failure": "fail", "error": "fail"}


def _bucket_state(bucket: str) -> str:
    if bucket in _FAILING_BUCKETS:
        return CHECK_FAILED
    if bucket in _PASSING_BUCKETS:
        return CHECK_PASSED
    return CHECK_PENDING


@dataclass
class CommitChecks:
    """GitHub's checks on one commit, each `{name, bucket, url}`; *error* where either read failed,
    and then *results* decide nothing."""

    results: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None


def commit_checks(root: Path, repo: str, ref: str) -> CommitChecks:
    """The check runs and commit statuses on *ref* (a SHA, or a branch for its latest commit): two
    `gh api` GETs. A check run more than once is read at its latest run. Blocking."""
    quoted = quote(ref, safe="")
    out = CommitChecks()
    latest: Dict[str, Dict[str, Any]] = {}
    runs, error = _every_page(root, f"repos/{repo}/commits/{quoted}/check-runs", "check_runs")
    if error is None:
        try:
            for run in runs:
                name = str(run.get("name") or "")
                if not name:
                    continue
                if name in latest and int(latest[name].get("id") or 0) > int(run.get("id") or 0):
                    continue
                latest[name] = run
        except (ValueError, AttributeError, TypeError) as exc:
            out.error = f"the check runs on {ref} could not be read: {exc}"
    else:
        out.error = f"the check runs on {ref} could not be read: {error}"
    for name, run in latest.items():
        done = str(run.get("status") or "").lower() == "completed"
        bucket = _RUN_BUCKETS.get(str(run.get("conclusion") or "").lower(), "pending")
        out.results.append(
            {"name": name, "bucket": bucket if done else "pending", "url": run.get("html_url")}
        )
    statuses, error = _every_page(root, f"repos/{repo}/commits/{quoted}/status", "statuses")
    if error is None:
        try:
            for each in statuses:
                name = str(each.get("context") or "")
                if name and name not in latest:
                    bucket = _STATUS_BUCKETS.get(str(each.get("state") or "").lower(), "pending")
                    out.results.append(
                        {"name": name, "bucket": bucket, "url": each.get("target_url")}
                    )
        except (ValueError, AttributeError, TypeError) as exc:
            out.error = out.error or f"the commit status of {ref} could not be read: {exc}"
    else:
        out.error = out.error or f"the commit status of {ref} could not be read: {error}"
    return out


def _every_page(root: Path, path: str, key: str) -> Tuple[List[Any], Optional[str]]:
    """Every entry of *key* in the paged GET of *path*, 100 a page (F1146: one page read alone
    left a counted check past the first 100 pending until the cutoff), or the error that stopped
    it. A page short of 100, or the `total_count` reached, is the last."""
    entries: List[Any] = []
    for page in range(1, COMMIT_READ_MAX_PAGES + 1):
        suffix = "?per_page=100" if page == 1 else f"?per_page=100&page={page}"
        answer = gh(root, "api", path + suffix)
        if answer.returncode != 0:
            return entries, _gh_error(answer)
        try:
            body = _json_of(answer) or {}
            rows = list(body.get(key) or [])
            total = body.get("total_count")
        except (ValueError, AttributeError, TypeError) as exc:
            return entries, str(exc)
        entries.extend(rows)
        if len(rows) < 100 or (isinstance(total, int) and len(entries) >= total):
            break
    return entries, None


def _on_main(bucket: str, error: Optional[str]) -> str:
    if error:
        return ON_MAIN_NONE
    if bucket in _FAILING_BUCKETS:
        return ON_MAIN_FAILED
    if bucket in _PASSING_BUCKETS:
        return ON_MAIN_PASSED
    return ON_MAIN_NONE


def never_reported(counted: Sequence[str], results: Sequence[Dict[str, Any]]) -> List[str]:
    """The counted names no check on the commit carries, once every check there has finished
    (F1218). Such a name would read pending for ever -- a name split at its comma, a job renamed --
    so CI never concludes and a failure is never seen. None while any check is still running, since
    a job can start late."""
    if not results or any(str(r.get("bucket") or "pending") == "pending" for r in results):
        return []
    reported = {str(r.get("name")) for r in results}
    return [name for name in counted if name not in reported]


def never_reported_error(
    never: Sequence[str], reported: Sequence[str], sha: str, *, from_github: bool
) -> str:
    """What `read_ci` says about *never* (F1218): which names, what the commit does carry, and
    where the names come from, so the operator knows what to correct."""
    missing = ", ".join(f"`{name}`" for name in never)
    present = ", ".join(f"`{name}`" for name in reported) or "none"
    where = (
        "GitHub requires it on the base branch, but no workflow runs a check of that name"
        if from_github
        else f"correct the project's check names ({CI_CHECK_NAMES}), one name per line, as GitHub "
        "shows them"
    )
    return (
        f"every check on {sha[:12]} has finished, and none is named {missing}, so CI would never "
        f"conclude: {where}. The checks on that commit are {present}."
    )


def read_ci(root: Path, main_branch: str, sha: str, listed: Sequence[str]) -> Dict[str, Any]:
    """CI's result on the PR's head *sha* from the counted checks alone (FR-3), each failing one
    compared with the same check on GitHub's latest commit of *main_branch* (FR-11). Answers
    `{state, head_sha, checks: [{name, state, url, main_result?}], main_error, error}`; `state` is None
    where GitHub could not be read, which decides nothing. Blocking."""
    out: Dict[str, Any] = {"state": None, "head_sha": sha, "checks": [], "error": None}
    repo = github_repo(root)
    if repo is None:
        out["error"] = "the project directory has no GitHub remote"
        return out
    required = required_checks(root, main_branch)
    counted = counted_checks(required, listed)
    if not counted:
        out["error"] = nothing_to_wait_for(required, listed, main_branch)
        return out
    head = commit_checks(root, repo, sha)
    if head.error:
        out["error"] = head.error
        return out
    by_name: Dict[str, Dict[str, Any]] = {}
    for result in head.results:
        by_name.setdefault(result["name"], result)
    never = never_reported(counted, head.results)
    if never:
        out["error"] = never_reported_error(
            never, sorted(by_name), sha, from_github=bool(required.names)
        )
        return out
    for name in counted:
        result = by_name.get(name) or {}
        state = _bucket_state(str(result.get("bucket") or "pending"))
        out["checks"].append({"name": name, "state": state, "url": result.get("url")})
    state = judge(counted, head.results)
    failing = [check for check in out["checks"] if check["state"] == CHECK_FAILED]
    if failing:
        main = commit_checks(root, repo, main_branch)
        on_main: Dict[str, Dict[str, Any]] = {}
        for result in main.results:
            on_main.setdefault(result["name"], result)
        for check in failing:
            bucket = str((on_main.get(check["name"]) or {}).get("bucket") or "")
            check["main_result"] = _on_main(bucket, main.error)
        out["main_error"] = main.error
        if all(check["main_result"] == ON_MAIN_FAILED for check in failing):
            state = CI_FAILING_ON_MAIN
    out["state"] = state
    return out


def ci_report(display_id: str, read: Dict[str, Any], main_branch: str) -> str:
    """The send-back of the latest task pushed when CI failed on the head (FR-7, FR-11): each
    failing counted check that does not also fail on main, its link, and what main said of it."""
    sha = str(read.get("head_sha") or "")[:12]
    lines = [
        f"CI failed on the build's pull request at {sha}, the commit task {display_id}'s push "
        "made:",
        "",
    ]
    for check in read.get("checks") or []:
        if check.get("state") != CHECK_FAILED or check.get("main_result") == ON_MAIN_FAILED:
            continue
        if check.get("main_result") == ON_MAIN_PASSED:
            said = f"it passed on the latest commit of {main_branch}"
        elif read.get("main_error"):
            said = f"main had no result for it: {read['main_error']}"
        else:
            said = f"main had no result for it on the latest commit of {main_branch}"
        lines.append(f"- `{check['name']}` failed: {check.get('url') or 'no link'} ({said})")
    also = [c["name"] for c in read.get("checks") or [] if c.get("main_result") == ON_MAIN_FAILED]
    if also:
        lines += ["", f"Failing on {main_branch} too, so not this task's: {', '.join(also)}."]
    lines += [
        "",
        "Fix it on the task's branch and complete the task again; its next push runs CI again.",
    ]
    return "\n".join(lines)


# --- git -----------------------------------------------------------------------------------------


def build_branch_name(build_id: str) -> str:
    return f"{BRANCH_PREFIX}{build_id}"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    from .project_checks import _git as git

    return git(root, *args)


def _net(root: Path, *args: str) -> subprocess.CompletedProcess:
    """A git call that reaches the remote: never prompts for a credential, bounded in time."""
    try:
        return traces.run(
            ["git", *args],
            ok_codes=(0, 1, 128),
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=NETWORK_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(args, 1, "", f"{type(exc).__name__}: {exc}")


def _sha(root: Path, ref: str) -> Optional[str]:
    result = _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    sha = (result.stdout or "").strip()
    return sha if result.returncode == 0 and sha else None


def _contains(root: Path, ancestor: str, descendant: str) -> bool:
    return (
        ancestor == descendant
        or _git(root, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0
    )


def _merge_tree(root: Path, ours: str, theirs: str) -> Tuple[Optional[str], List[str]]:
    """`(tree, [])` of *theirs* merged onto *ours* with plumbing, or `(None, conflicting paths)`."""
    merged = _git(root, "merge-tree", "--write-tree", "--name-only", ours, theirs)
    lines = (merged.stdout or "").splitlines()
    if merged.returncode == 0 and lines:
        return lines[0].strip(), []
    paths: List[str] = []
    for line in lines[1:]:
        if not line.strip():
            break
        paths.append(line.strip())
    return None, paths or ["(unknown path)"]


def _settle_with_main(
    root: Path,
    local: str,
    remote_main: str,
    shas: Sequence[str],
    generated: Optional["generated_files.Settings"],
    paths: List[str],
    tree: Optional[str],
    message: str,
) -> Any:
    """The build branch *local* with GitHub's main merged in (FR-8), as `(base, start)`: *base* is
    what the checks compare against, *start* what the task's targets are merged onto. Or a
    `Prepared` reporting why neither can be had. *tree*/*paths* are `_merge_tree(local,
    remote_main)`.

    Where that merge conflicts and a task target already descends from both, the task has made
    that merge, and its work starts from the target (F1216); *base* is the merge with the
    conflicting paths resolved as the target resolved them, holding none of the task's other work.
    A conflict only in the project's generated paths is merged with them rebuilt, as
    `build_chain` does for task work. Only otherwise is it a conflict with main, which nothing on
    the task branch could clear."""
    from . import generated_files

    if tree is None:
        for sha in reversed(list(shas)):
            if _contains(root, local, sha) and _contains(root, remote_main, sha):
                resolved = _resolved_as(root, local, remote_main, sha)
                note = f"{message}\n\nConflicts resolved as {sha[:12]} resolved them."
                made = _commit_merge(root, resolved, local, remote_main, note) if resolved else None
                return (made if isinstance(made, str) else remote_main), sha
        if generated_files.rebuildable(generated, paths):
            assert generated is not None
            outcome = generated_files.rebuild(root, local, remote_main, generated, message, paths)
            if isinstance(outcome, generated_files.Rebuilt):
                return outcome.commit, outcome.commit
            return Prepared(conflict=paths, with_main=True, rebuild_failure=outcome)
        return Prepared(conflict=paths, with_main=True)
    made = _commit_merge(root, tree, local, remote_main, message)
    return (made, made) if isinstance(made, str) else made


def _commit_merge(root: Path, tree: str, ours: str, theirs: str, message: str) -> Any:
    """The merge commit of *tree* with parents *ours* and *theirs*, or a `Prepared` error."""
    commit = _git(root, "commit-tree", tree, "-p", ours, "-p", theirs, "-m", message)
    if commit.returncode != 0:
        return Prepared(error=f"git commit-tree failed: {(commit.stderr or '').strip()[:300]}")
    return commit.stdout.strip()


def _resolved_as(root: Path, ours: str, theirs: str, target: str) -> Optional[str]:
    """The tree of *theirs* merged onto *ours* with each conflicting path taken from *target*
    (absent there: removed), built in a scratch index. None where git cannot.

    The merge is path by path (`no-renames`): with rename detection a conflict between two hashed
    bundle names is reported under one of them, and taking that one path from *target* leaves the
    other side's file behind, which conflicts again when *target* is merged on."""
    merged = _git(
        root, "merge-tree", "--write-tree", "--name-only", "-X", "no-renames", ours, theirs
    )
    lines = (merged.stdout or "").splitlines()
    if merged.returncode != 1 or not lines:
        return None
    paths: List[str] = []
    for line in lines[1:]:
        if not line.strip():
            break
        paths.append(line.strip())
    with tempfile.TemporaryDirectory(prefix="aw-resolve-") as scratch:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index")}

        def git(*args: str, env: Dict[str, str]) -> subprocess.CompletedProcess:
            try:
                return traces.run(
                    ["git", *args],
                    ok_codes=(0, 1, 128),
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=NETWORK_TIMEOUT_SECONDS,
                    env=env,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return subprocess.CompletedProcess(args, 1, "", f"{type(exc).__name__}: {exc}")

        if git("read-tree", lines[0].strip(), env=env).returncode != 0:
            return None
        for path in paths:
            entry = (_git(root, "ls-tree", target, "--", path).stdout or "").strip()
            if entry:
                meta, _, _name = entry.partition("\t")
                mode, _kind, blob = meta.split()
                cacheinfo = f"{mode},{blob},{path}"
                done = git("update-index", "--add", "--cacheinfo", cacheinfo, env=env)
            else:
                done = git("update-index", "--force-remove", "--", path, env=env)
            if done.returncode != 0:
                return None
        written = git("write-tree", env=env)
    tree = (written.stdout or "").strip()
    return tree if written.returncode == 0 and tree else None


@dataclass
class Prepared:
    """What `prepare` built: the tree a PR build's task is checked on, and what would be pushed."""

    #: GitHub's main, as fetched.
    remote_main: Optional[str] = None
    #: The build branch, with GitHub's main merged in where it had moved (FR-8).
    base: Optional[str] = None
    #: *base* with the task's work merged on: what the checks run on.
    merged: Optional[str] = None
    #: Conflicting paths, and whether they conflict with GitHub's main rather than the task's work.
    conflict: List[str] = field(default_factory=list)
    with_main: bool = False
    error: str = ""
    #: Each target whose generated files were rebuilt to merge onto *base* (`generated_files`).
    regenerated: List[Dict[str, Any]] = field(default_factory=list)
    #: The rebuild that failed, where *conflict* is in generated files only.
    rebuild_failure: Optional["generated_files.Failure"] = None


def prepare(
    root: Path,
    remote: str,
    main_branch: str,
    branch: str,
    task_id: str,
    shas: Sequence[str],
    generated: Optional["generated_files.Settings"] = None,
    *,
    start_from: Optional[str] = None,
) -> Prepared:
    """Fetch GitHub's main, merge it into the build branch where it moved (FR-8), and merge the
    task's targets on with plumbing: no checkout and no branch moves. Blocking.

    *generated*: the project's generated-files setting, with which the task's work that conflicts
    only in those paths is merged with them rebuilt (`landing_queue.build_chain`).
    *start_from*: the commit to build on in place of the local build branch, where that branch is
    a squashed commit made before push-time squash was removed (`restored_chain`)."""
    from .landing_queue import build_chain

    tracking = f"refs/remotes/{remote}/{main_branch}"
    fetched = _net(root, "fetch", "-q", remote, f"+refs/heads/{main_branch}:{tracking}")
    if fetched.returncode != 0:
        said = (fetched.stderr or fetched.stdout or "").strip()[:1500]
        said = said or f"git fetch exited {fetched.returncode}"
        return Prepared(error=f"could not fetch {main_branch} from {remote}: {said}")
    remote_main = _sha(root, tracking)
    if remote_main is None:
        return Prepared(error=f"{remote} has no branch {main_branch}")
    local = start_from or _sha(root, f"refs/heads/{branch}")
    base = start = local or remote_main
    if local is not None and not _contains(root, remote_main, local):
        tree, paths = _merge_tree(root, local, remote_main)
        message = f"Merge {remote}/{main_branch} into {branch}"
        settled = _settle_with_main(root, local, remote_main, shas, generated, paths, tree, message)
        if isinstance(settled, Prepared):
            settled.remote_main = remote_main
            return settled
        base, start = settled
    chain = build_chain(root, start, [(task_id, list(shas))], generated)
    if chain.error:
        return Prepared(remote_main=remote_main, base=base, error=chain.error)
    if chain.conflicts:
        # Whose merge clears it (FR-3): the build branch's, unless the work merges cleanly onto
        # the build branch as it stood and conflicts only once GitHub's main is merged in -- or
        # there is no build branch yet, and the work conflicts with main itself.
        with_main = local is None
        if local is not None and start != local:
            alone = build_chain(root, local, [(task_id, list(shas))], generated)
            with_main = not alone.error and not alone.conflicts
        return Prepared(
            remote_main=remote_main,
            base=base,
            conflict=list(chain.conflicts[0][1]),
            with_main=with_main,
            rebuild_failure=chain.rebuild_failures.get(task_id),
        )
    merged = chain.prefixes[-1] if chain.prefixes else start
    return Prepared(
        remote_main=remote_main,
        base=base,
        merged=merged,
        regenerated=list(chain.regenerated.get(task_id, [])),
    )


@dataclass
class Pushed:
    sha: Optional[str] = None
    error: str = ""
    #: The remote refused the lease: the branch on GitHub is not the one the Hub last pushed.
    refused: bool = False


def _same_tree_there(root: Path, remote: str, ref: str, commit: str) -> Optional[str]:
    """The commit *ref* names on *remote* when its tree is *commit*'s, else None: a branch moved
    to the very content the Hub is pushing is not somebody else's work (LOCDN-10)."""
    listed = _net(root, "ls-remote", remote, ref)
    fields = (listed.stdout or "").split() if listed.returncode == 0 else []
    there = fields[0] if fields else None
    if not there:
        return None
    if _sha(root, there) is None:
        _net(root, "fetch", "--quiet", "--no-tags", remote, ref)

    def tree(rev: str) -> str:
        found = _git(root, "rev-parse", "--verify", "--quiet", f"{rev}^{{tree}}")
        return (found.stdout or "").strip() if found.returncode == 0 else ""

    ours = tree(commit)
    return there if ours and tree(there) == ours else None


def push(
    root: Path,
    remote: str,
    branch: str,
    merged: str,
    expected: Optional[str],
) -> Pushed:
    """Push *merged*, the build branch's merge chain itself, to the build branch, replacing only
    *expected*, the commit the Hub last pushed (none: the branch must not exist yet). The local
    build branch is set to exactly what was pushed, so every task an earlier push carried stays an
    ancestor of it (`a-pull-request-build-lands-every-task-without-hand-repairs-and-says-
    truthfully-what-landed`, FR-1): there is no squash at push time (FR-2, D1). Blocking."""
    commit = merged
    ref = f"refs/heads/{branch}"

    def attempt(lease: Optional[str]) -> subprocess.CompletedProcess:
        return _net(
            root,
            "push",
            "--porcelain",
            f"--force-with-lease={ref}:{lease or ''}",
            remote,
            f"{commit}:{ref}",
        )

    pushed = attempt(expected)
    if pushed.returncode != 0:
        said = ((pushed.stderr or "") + (pushed.stdout or "")).strip()[:2000]
        refused = any(word in said for word in ("stale info", "rejected", "fetch first"))
        there = _same_tree_there(root, remote, ref, commit) if refused else None
        if there is not None:
            # Somebody moved the branch by hand to a commit holding exactly this tree (LOCDN-10:
            # a fast-forward prescribed as an unblock). Replacing it loses nothing, so the lease
            # moves to what is there now -- still refused if it moves again in between.
            pushed = attempt(there)
            if pushed.returncode == 0:
                _git(root, "update-ref", ref, commit)
                return Pushed(sha=commit)
            said = ((pushed.stderr or "") + (pushed.stdout or "")).strip()[:2000]
            refused = any(word in said for word in ("stale info", "rejected", "fetch first"))
        if refused:
            return Pushed(
                error=(
                    f"GitHub refused the push to {branch}: the branch there is not the one the "
                    f"Hub last pushed ({(expected or 'none')[:12]}), so somebody else pushed to "
                    f"it, and nothing was replaced.\n{said}"
                ),
                refused=True,
            )
        return Pushed(error=f"the push to {branch} failed: {said or 'git push failed'}")
    _git(root, "update-ref", ref, commit)
    return Pushed(sha=commit)


# --- the PR's title and description (FR-6) -------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _identifier_order(identifier: str) -> Tuple[int, str]:
    digits = identifier.rsplit("-", 1)[-1]
    return (int(digits) if digits.isdigit() else 0, identifier)


async def describe(session: AsyncSession, build: Any) -> Tuple[str, str]:
    """`(title, body)` of *build*'s PR: the spec's title; the spec path, each requirement the build
    serves by identifier and statement with its accepted evidence, and each task with its state."""
    from . import project_workspace, spec_reading
    from .db.models import (
        RequirementEvidence,
        SpecDocument,
        SpecRequirement,
        Task,
        TaskRequirementLink,
    )
    from .landing_queue import NOT_LANDED, latest_landing, nothing_to_land

    document = await session.get(SpecDocument, build.document_id)
    title = (document.title if document is not None else "") or f"Build {build.id}"
    tasks = list(
        (
            await session.execute(
                select(Task).where(Task.build_id == build.id).order_by(Task.created_at, Task.id)
            )
        ).scalars()
    )
    requirements: List[Any] = []
    if tasks:
        requirements = list(
            (
                await session.execute(
                    select(SpecRequirement)
                    .join(
                        TaskRequirementLink,
                        TaskRequirementLink.requirement_id == SpecRequirement.id,
                    )
                    .where(TaskRequirementLink.task_id.in_([task.id for task in tasks]))
                    .distinct()
                )
            ).scalars()
        )
    requirements.sort(key=lambda requirement: _identifier_order(requirement.identifier))
    evidence: Dict[str, List[str]] = {}
    if requirements:
        for requirement_id, evidence_id in (
            await session.execute(
                select(RequirementEvidence.requirement_id, RequirementEvidence.id)
                .where(
                    RequirementEvidence.requirement_id.in_([r.id for r in requirements]),
                    RequirementEvidence.review_state == "accepted",
                )
                .order_by(RequirementEvidence.produced_at)
            )
        ).all():
            evidence.setdefault(requirement_id, []).append(evidence_id)
    wording: Dict[str, Dict[str, Any]] = {}
    try:
        workspace = await project_workspace.resolve_project_workspace(session, build.project_id)
        payloads = await spec_reading.payloads_for_documents(
            session, workspace, [build.document_id]
        )
        wording = spec_reading.statements_by_key(payloads.get(build.document_id))
    except Exception:  # noqa: BLE001 -- a description without the wording beats no push
        wording = {}

    path = document.path if document is not None else build.document_id
    lines = [f"Built by AgentWeave from the specification `{path}`.", "", "## Requirements", ""]
    for requirement in requirements:
        statement = (wording.get(requirement.key) or {}).get("statement") or requirement.key
        accepted = evidence.get(requirement.id) or []
        lines.append(f"- **{requirement.identifier}** {statement}")
        lines.append(
            "  - accepted evidence: " + (", ".join(f"`{e}`" for e in accepted) or "none yet")
        )
    if not requirements:
        lines.append("- none")
    lines += ["", "## Tasks", ""]
    for task in tasks:
        landing = await latest_landing(session, task.id)
        state = task.status
        if landing is not None and task.status == "approved":
            if landing.state == NOT_LANDED and landing.reason in nothing_to_land():
                state = "approved, nothing to land"
            else:
                state = f"approved, {landing.state.replace('_', ' ')}"
        key = task.spec_task_key or task.display_id
        lines.append(f"- `{key}` {task.display_id} {task.title}: {state}")
    lines += [
        "",
        "Merging is yours: AgentWeave never merges, approves or retargets this pull request.",
    ]
    return title, "\n".join(lines) + "\n"


async def every_task_pushed(session: AsyncSession, build_id: str) -> bool:
    """Whether every task of the build is approved with its latest landing pushed (FR-5), or
    ended with nothing there to land (`a-pull-request-build-lands-every-task-without-hand-repairs-
    and-says-truthfully-what-landed`, FR-7)."""
    from .db.models import Task
    from .landing_queue import NOT_LANDED, latest_landing, nothing_to_land

    tasks = list((await session.execute(select(Task).where(Task.build_id == build_id))).scalars())
    if not tasks:
        return False
    for task in tasks:
        landing = await latest_landing(session, task.id)
        if task.status != "approved" or landing is None:
            return False
        if landing.state != PUSHED and not (
            landing.state == NOT_LANDED and landing.reason in nothing_to_land()
        ):
            return False
    return True


def _number_of(url: str) -> Optional[int]:
    found = re.search(r"/pull/(\d+)", url or "")
    return int(found.group(1)) if found else None


def sync_pr(
    root: Path,
    branch: str,
    main_branch: str,
    number: Optional[int],
    state: Optional[str],
    title: str,
    body: str,
    ready: bool,
) -> Dict[str, Any]:
    """Open the PR as a draft where there is none (FR-4), else rewrite its title and description
    (FR-6); then ready it or return it to draft as *ready* says (FR-5). Blocking. Answers
    `{number, url, state, error}`, `error` GitHub's own words where a call failed."""
    out: Dict[str, Any] = {"number": number, "url": None, "state": state, "error": None}
    handle, body_file = tempfile.mkstemp(prefix="aw-pr-", suffix=".md")
    with os.fdopen(handle, "w", encoding="utf-8") as written:
        written.write(body)
    try:
        if number is None:
            made = gh(
                root,
                "pr",
                "create",
                "--draft",
                "--base",
                main_branch,
                "--head",
                branch,
                "--title",
                title,
                "--body-file",
                body_file,
            )
            url = next((w for w in (made.stdout or "").split() if "/pull/" in w), "")
            if made.returncode != 0 or _number_of(url) is None:
                out["error"] = f"could not open the pull request: {_gh_error(made)}"
                return out
            out.update(number=_number_of(url), url=url, state=DRAFT)
        else:
            edited = gh(root, "pr", "edit", str(number), "--title", title, "--body-file", body_file)
            if edited.returncode != 0:
                out["error"] = f"could not update the pull request: {_gh_error(edited)}"
        if ready and out["state"] != READY:
            done = gh(root, "pr", "ready", str(out["number"]))
            if done.returncode == 0:
                out["state"] = READY
            else:
                out["error"] = f"could not mark the pull request ready: {_gh_error(done)}"
        elif not ready and out["state"] == READY:
            done = gh(root, "pr", "ready", str(out["number"]), "--undo")
            if done.returncode == 0:
                out["state"] = DRAFT
            else:
                out["error"] = f"could not return the pull request to draft: {_gh_error(done)}"
        return out
    finally:
        with contextlib.suppress(OSError):
            os.unlink(body_file)


async def _record_pr(build_id: str, synced: Dict[str, Any]) -> None:
    from .db.engine import async_session_factory
    from .db.models import Build

    async with async_session_factory() as session:
        build = await session.get(Build, build_id)
        if build is None:
            return
        if synced.get("number") is not None:
            build.pr_number = synced["number"]
        if synced.get("url"):
            build.pr_url = synced["url"]
        if synced.get("state"):
            build.pr_state = synced["state"]
        build.pr_last_asked_at = _now()
        build.pr_error = synced.get("error")
        await session.commit()


async def refresh(build_id: str, *, opening: bool = False) -> None:
    """Rewrite the build's PR from its tasks now: open it as a draft where *opening* and there is
    none, rewrite its title and description, and ready it or return it to draft (FR-4..FR-6).
    Nothing where the build has no open PR and is not opening one."""
    from . import blocking, project_workspace
    from .db.engine import async_session_factory
    from .db.models import Build, Project

    async with async_session_factory() as session:
        build = await session.get(Build, build_id)
        if build is None:
            return
        if build.pr_number is None and not opening:
            return
        if build.pr_number is not None and build.pr_state not in (DRAFT, READY):
            return  # merged or closed: not the Hub's to change
        project = await session.get(Project, build.project_id)
        try:
            root = (
                await project_workspace.resolve_project_workspace(session, build.project_id)
            ).root
        except Exception:  # noqa: BLE001 -- nowhere to talk to GitHub from
            return
        title, body = await describe(session, build)
        ready = await every_task_pushed(session, build.id)
        if project is not None and project.pr_ci_full_check:
            ci = build.pr_ci or {}
            ready = ready and ci.get("state") == CHECK_PASSED
            ready = ready and ci.get("head_sha") == build.pr_pushed_sha
        number, state = build.pr_number, build.pr_state
        main_branch = (project.main_branch if project is not None else None) or "main"
        await session.commit()
    synced = await blocking.run(
        sync_pr, root, build_branch_name(build_id), main_branch, number, state, title, body, ready
    )
    await _record_pr(build_id, synced)


# --- a task of the build sent back returns the PR to draft (FR-5) --------------------------------

_SENT_BACK_KEY = "pull_request_sent_back"


def sent_back_after_commit(session: AsyncSession, task: Any) -> None:
    """Once the caller's transaction commits, return *task*'s build's PR to draft and rewrite its
    description: a task of the build left `approved`, so not every task is pushed (FR-5)."""
    if task.build_id:
        session.sync_session.info.setdefault(_SENT_BACK_KEY, set()).add(
            (task.project_id, task.build_id)
        )


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return
    builds = session.info.pop(_SENT_BACK_KEY, set())
    if not builds:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    from . import landing_queue

    for project_id, build_id in builds:
        landing_queue._start(
            project_id,
            _refresh_locked(project_id, build_id),
            f"return the pull request of {build_id} to draft",
        )


@event.listens_for(Session, "after_transaction_end")
def _after_transaction_end(session: Session, transaction) -> None:
    if transaction.parent is None:
        session.info.pop(_SENT_BACK_KEY, None)


async def _refresh_locked(project_id: str, build_id: str) -> None:
    """`refresh` behind the project's landing queue, so it never races a push to the same PR."""
    from . import landing_queue

    async with landing_queue._lock(project_id):
        await refresh(build_id)


# --- landing one approved task on the PR ---------------------------------------------------------


def _conflict_report(
    display_id: str, paths: Sequence[str], with_main: bool, main: str, branch: str
) -> str:
    """The merge-needed send-back, naming the branch whose merge into the task's branch clears
    the conflict: GitHub's *main* only when the conflict is with it, else the build branch
    *branch* (`a-pull-request-build-lands-every-task-without-hand-repairs-and-says-truthfully-
    what-landed`, FR-3)."""
    listed = ", ".join(list(paths)[:10])
    if with_main:
        return (
            f"Task {display_id}'s work does not merge cleanly onto GitHub's {main} before its push "
            f"to the build's pull request: {listed}. Merge {main} from GitHub into the task's "
            "branch, resolve the conflict, and complete the task again. Nothing was pushed."
        )
    return (
        f"Task {display_id}'s work does not merge cleanly onto the build branch {branch} before "
        f"its push to the build's pull request: {listed}. Merge {branch} into the task's branch, "
        "resolve the conflict, and complete the task again. Nothing was pushed."
    )


def restored_chain(root: Path, branch: str, pushed: Optional[str], chain: Optional[str]) -> str:
    """The merge chain to build on in place of the local build branch, or `""` to build on it.

    Before push-time squash was removed (FR-2, D1) a build's push was one commit on main holding
    the chain's tree, and the local build branch was reset to it, so a task branched from the
    chain conflicted on every earlier task's work. Where the local branch is still that squashed
    commit *pushed*, and *chain* -- the merge chain the push squashed, as its batch recorded it --
    is still in the repository with the same tree, the next push builds on *chain* and replaces
    the squashed commit, still under a lease naming it (FR-1's one exception). Blocking."""
    if not pushed or not chain or chain == pushed:
        return ""
    if _sha(root, f"refs/heads/{branch}") != pushed or _sha(root, chain) is None:
        return ""

    def tree(rev: str) -> str:
        found = _git(root, "rev-parse", "--verify", "--quiet", f"{rev}^{{tree}}")
        return (found.stdout or "").strip() if found.returncode == 0 else ""

    ours = tree(pushed)
    return chain if ours and tree(chain) == ours else ""


async def land(landing_id: str, checks: List[Dict[str, Any]]) -> bool:
    """Land one PR build's approved task on its pull request: prepared on the build branch with
    GitHub's main merged in (FR-8), checked as a batch of one (FR-3), pushed (FR-4, FR-7), and the
    PR opened, described, readied or drafted (FR-4..FR-6). `False` where the Hub could not produce
    a result and the landing waits in the queue for another try."""
    from . import blocking, generated_files, landing_queue, project_checks, project_workspace
    from .db.engine import async_session_factory
    from .db.models import Build, LandingBatch, Project, Task, TaskLanding
    from .task_transitions import SEND_BACK_DEFECT, SEND_BACK_MERGE_NEEDED
    from .utils import short_id

    lq = landing_queue
    batch_id = f"lbat-{short_id()}"
    why = ""
    async with async_session_factory() as session:
        landing = await session.get(TaskLanding, landing_id)
        task = await session.get(Task, landing.task_id) if landing is not None else None
        build = await session.get(Build, task.build_id) if task and task.build_id else None
        project = await session.get(Project, landing.project_id) if landing is not None else None
        if landing is None or task is None or build is None or project is None:
            return True
        root: Optional[Path] = None
        try:
            root = (await project_workspace.resolve_project_workspace(session, project.id)).root
        except Exception as exc:  # noqa: BLE001 -- recorded on the landing
            why = f"the project directory is unavailable: {exc}"
        main_branch = project.main_branch
        generated = generated_files.settings_of(project)
        ci_on = bool(project.pr_ci_full_check)
        expected = build.pr_pushed_sha
        # The merge chain the last push carried, as its batch recorded it: the same commit as the
        # push, unless that push squashed it (`restored_chain`).
        last_chain = (
            (
                await session.execute(
                    select(LandingBatch.merged_sha)
                    .join(TaskLanding, TaskLanding.batch_id == LandingBatch.id)
                    .where(
                        TaskLanding.project_id == project.id,
                        TaskLanding.landed_sha == expected,
                        LandingBatch.merged_sha.is_not(None),
                    )
                    .order_by(TaskLanding.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if expected
            else None
        )
        display, task_id = task.display_id, task.id
        build_id, project_id = build.id, project.id
        shas = lq.target_shas(landing)
        unchecked = landing.unchecked
        merged_already = build.pr_state == MERGED
        await session.commit()
    if merged_already:
        # Landed is final (FR-4, FR-5): a landing reaching a build whose PR merged records no
        # outcome. Its tasks pushed there read landed (`_apply`); the queued row is withdrawn.
        await _withdraw_queued(landing_id)
        return True
    if root is None or not main_branch:
        await _not_pushed(landing_id, build_id, why or "the project has no main branch set")
        return True
    if not shas:
        await _nothing_to_push(landing_id, build_id)
        return True
    remote = await blocking.run(github_remote, root)
    if remote is None:
        await _not_pushed(landing_id, build_id, "the project directory has no GitHub remote")
        return True
    # Before each push GitHub is asked whether the PR is still open (FR-9): the branch of a PR
    # merged or closed there takes no more work.
    await ask(project_id, build_id)
    async with async_session_factory() as session:
        build = await session.get(Build, build_id)
        ended = build.pr_state if build is not None and build.pr_state in (MERGED, CLOSED) else None
        await session.commit()
    if ended == MERGED:
        # Found merged by the ask just made: as above.
        await _withdraw_queued(landing_id)
        return True
    if ended is not None:
        await _not_pushed(
            landing_id,
            build_id,
            f"the build's pull request was {ended} on GitHub, so nothing more is pushed to it",
        )
        return True
    async with async_session_factory() as session:
        session.add(
            LandingBatch(
                id=batch_id,
                project_id=project_id,
                base_sha="",
                state="checking",
                task_ids=[task_id],
                prefixes=[],
                results=[],
                narrowing=[],
                ready_at=landing.created_at,  # its landing record (FR-7)
                check_runs=0,
            )
        )
        await session.commit()
    if not await lq._claim([landing_id], lq.CHECKING, batch_id):
        await lq._end_batch(batch_id, "failed", error="the landing was no longer queued")
        return True
    if not await lq._drop_unapproved([landing]):
        await lq._end_batch(batch_id, "failed", error="the task is no longer approved")
        return True
    branch = build_branch_name(build_id)
    repo = root
    start_from = await blocking.run(restored_chain, repo, branch, expected, last_chain)
    prepared = await blocking.run(
        lambda: prepare(
            repo,
            remote,
            main_branch,
            branch,
            task_id,
            shas,
            generated,
            start_from=start_from or None,
        )
    )
    if prepared.error:
        await lq._requeue([landing_id])
        await lq._end_batch(batch_id, "failed", error=prepared.error)
        await _record_error(build_id, prepared.error)
        return False
    if prepared.conflict:
        against = f"GitHub's {main_branch}" if prepared.with_main else f"the build branch {branch}"
        failure = prepared.rebuild_failure
        await lq._end_batch(batch_id, "failed", error="a merge conflict before the push")
        await lq._send_back(
            landing_id,
            batch_id,
            (
                generated_files.failure_report(
                    failure, display, "before its push to the build's pull request"
                )
                if failure is not None
                else _conflict_report(
                    display, prepared.conflict, prepared.with_main, main_branch, branch
                )
            ),
            SEND_BACK_MERGE_NEEDED,
            (
                "Rebuilding its generated files failed before its push to the build's pull "
                f"request: {failure.reason}."
                if failure is not None
                else f"Its work conflicts with {against} before its push to the build's pull "
                "request: merge it again."
            ),
        )
        return True
    if prepared.regenerated:
        await lq.record_regenerated([(landing_id, prepared.regenerated)], batch_id=batch_id)
    base, merged = prepared.base or "", prepared.merged or ""
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        batch.base_sha, batch.merged_sha, batch.prefixes = base, merged, [merged]
        await session.commit()
    # With the PR's CI as the full check the landing-phase checks are CI's to run, on GitHub, so
    # none runs here; the pre-review checks ran as before (`the-pr-s-ci-is-the-full-check`, FR-2).
    if checks and not unchecked and not ci_on:
        outcome = await lq.run_batch_checks(
            root, project_id, batch_id, base, merged, checks, [landing]
        )
        unjudged_again = outcome.unjudged and await lq._previous_batch_unjudged(
            batch_id, project_id, [task_id]
        )
        cannot = project_checks.could_not_run_results(outcome.results)
        if cannot:
            # A check whose command could not start judged nothing: nothing is pushed, nobody is
            # sent back, and the task waits, approved, for the next try
            # (`a-check-that-cannot-run-says-so-and-is-never-silently-excused`, FR-6, FR-11).
            await lq._requeue([landing_id])
            await lq._end_batch(
                batch_id,
                "failed",
                error=(
                    f"{lq.COULD_NOT_RUN_PREFIX} {project_checks.could_not_run_summary(cannot)}; "
                    "nothing was pushed, and the task waits for the next try"
                ),
            )
            return False
        if outcome.state == "error" and not unjudged_again:
            # The Hub produced no verdict (or a first unjudged timeout): tried again later.
            await lq._requeue([landing_id])
            await lq._end_batch(batch_id, "failed", error=outcome.error)
            return False
        own = [
            result
            for result in outcome.results
            if project_checks.failed(result) and not project_checks.preexisting(result)
        ]
        if unjudged_again or own:
            if unjudged_again:
                timed = next(r for r in outcome.results if project_checks.unjudged_timeout(r))
                report = lq._timeout_report(batch_id, outcome, timed, display, [])
            else:
                report = lq._failure_report(batch_id, outcome, own[0], display, [])
            await lq._end_batch(batch_id, "failed", error="the checks failed: nothing was pushed")
            await lq._send_back(
                landing_id,
                batch_id,
                report,
                SEND_BACK_DEFECT,
                "The project's checks failed on the build branch with its work merged in.",
            )
            return True
    if not await lq._drop_unapproved([landing]):
        await lq._end_batch(batch_id, "failed", error="the task is no longer approved")
        return True
    pushed = await blocking.run(lambda: push(repo, remote, branch, merged, expected))
    if pushed.sha is None:
        await lq._end_batch(batch_id, "failed", error=pushed.error)
        await _not_pushed(landing_id, build_id, pushed.error)
        return True
    async with async_session_factory() as session:
        row = await session.get(TaskLanding, landing_id)
        row.state, row.landed_sha, row.ended_at = PUSHED, pushed.sha, _now()
        row.reason = f"pushed to {branch}"
        build = await session.get(Build, build_id)
        build.pr_pushed_sha, build.pr_error = pushed.sha, None
        batch = await session.get(LandingBatch, batch_id)
        batch.state, batch.ended_at = PUSHED, _now()
        await lq._close_batch_run(session, batch)
        if ci_on:
            await ci_pushed(session, build, row)
        await session.commit()
        await lq._announce(session, [landing_id])
    await refresh(build_id, opening=True)
    if ci_on:
        watch_ci(project_id, build_id)
    return True


async def _record_error(build_id: str, error: str) -> None:
    from .db.engine import async_session_factory
    from .db.models import Build

    async with async_session_factory() as session:
        build = await session.get(Build, build_id)
        if build is not None:
            build.pr_error = error[:4000]
            await session.commit()


async def _not_pushed(landing_id: str, build_id: str, reason: str) -> None:
    """Nothing was pushed for the landing: it ends `not_landed` with *reason*, which the build
    shows (FR-7, FR-13); retrying the task's integration queues it again."""
    from . import landing_queue
    from .db.engine import async_session_factory
    from .db.models import Build, TaskLanding

    async with async_session_factory() as session:
        row = await session.get(TaskLanding, landing_id)
        if row is not None:
            row.state, row.reason, row.ended_at = landing_queue.NOT_LANDED, reason, _now()
        build = await session.get(Build, build_id)
        if build is not None:
            build.pr_error = reason[:4000]
        await session.commit()
        await landing_queue._announce(session, [landing_id])


async def _nothing_to_push(landing_id: str, build_id: str) -> None:
    """Approval named no commit of the task's work: the landing ends `not_landed` with
    `NOTHING_TO_PUSH`, a reason that counts the task done, not as a fault on the build (FR-7); the
    PR is rewritten, since the task no longer holds it in draft."""
    from . import landing_queue
    from .db.engine import async_session_factory
    from .db.models import TaskLanding

    async with async_session_factory() as session:
        row = await session.get(TaskLanding, landing_id)
        if row is not None:
            row.state, row.reason, row.ended_at = landing_queue.NOT_LANDED, NOTHING_TO_PUSH, _now()
        await session.commit()
        await landing_queue._announce(session, [landing_id])
    await refresh(build_id)


async def _withdraw_queued(landing_id: str) -> None:
    """Remove a landing that never ran: nothing was attempted, so there is no outcome to record."""
    from . import landing_queue
    from .db.engine import async_session_factory
    from .db.models import TaskLanding

    async with async_session_factory() as session:
        row = await session.get(TaskLanding, landing_id)
        if row is not None and row.state in landing_queue.OPEN:
            await session.delete(row)
        await session.commit()


# --- noticing a merged or closed PR (FR-9, FR-10) ------------------------------------------------

MERGED = "merged"
CLOSED = "closed"

#: The asks in flight, one per project: an action while one runs joins it rather than asking again.
_asking: Dict[Tuple[int, str], "asyncio.Task[Any]"] = {}


def notice(project_id: str, why: str) -> None:
    """Something is about to start in *project_id*, or the operator is looking (FR-9): ask GitHub
    about its builds' open PRs in the background. Never waits and never raises -- a slow GitHub
    must not delay a turn starting -- and joins an ask already in flight. Nothing else is
    scheduled: the one timer is `watch_ci`'s, while CI on a head is pending."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    key = (id(loop), project_id)
    running = _asking.get(key)
    if running is not None and not running.done():
        return
    try:
        job = loop.create_task(_ask_logged(project_id, why))
    except Exception:  # noqa: BLE001
        logger.warning("could not ask GitHub about %s's pull requests", project_id, exc_info=True)
        return
    _asking[key] = job

    def _done(finished: "asyncio.Task[Any]") -> None:
        if _asking.get(key) is finished:
            del _asking[key]

    job.add_done_callback(_done)


async def _ask_logged(project_id: str, why: str) -> None:
    try:
        await ask(project_id)
    except Exception:  # noqa: BLE001 -- the next action asks again
        logger.warning("asking GitHub about %s (%s) failed", project_id, why, exc_info=True)


async def settle_asks() -> None:
    """Wait for the asks in flight (tests)."""
    pending = [job for job in _asking.values() if not job.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def open_pr_builds(session: AsyncSession, project_id: Optional[str] = None) -> List[Any]:
    """The builds whose PR is open on GitHub as far as the Hub last knew (draft or ready)."""
    from .builds import LANDING_PULL_REQUEST
    from .db.models import Build

    query = select(Build).where(
        Build.landing == LANDING_PULL_REQUEST,
        Build.pr_number.is_not(None),
        Build.pr_state.in_((DRAFT, READY)),
    )
    if project_id is not None:
        query = query.where(Build.project_id == project_id)
    return list((await session.execute(query)).scalars())


def read_pr(root: Path, number: int) -> Dict[str, Any]:
    """GitHub's word on PR *number*: `{state, merge_commit, error}`, *state* one of `draft`,
    `ready`, `merged`, `closed`, or None with *error* where it could not be read. Blocking."""
    import json

    def failed(error: str) -> Dict[str, Any]:
        return {"state": None, "merge_commit": None, "error": error}

    answered = gh(root, "pr", "view", str(number), "--json", "state,isDraft,mergeCommit")
    if answered.returncode != 0:
        return failed(f"could not read the pull request: {_gh_error(answered)}")
    try:
        data = json.loads(answered.stdout or "{}")
    except ValueError:
        return failed(f"GitHub's answer was not JSON: {(answered.stdout or '')[:300]}")
    state = str(data.get("state") or "").upper()
    if state == "MERGED":
        merge_commit = (data.get("mergeCommit") or {}).get("oid") or None
        return {"state": MERGED, "merge_commit": merge_commit, "error": None}
    if state == "CLOSED":
        return {"state": CLOSED, "merge_commit": None, "error": None}
    if state == "OPEN":
        open_state = DRAFT if data.get("isDraft") else READY
        return {"state": open_state, "merge_commit": None, "error": None}
    return failed(f"GitHub answered the pull request's state as {state!r}")


async def ask(project_id: str, build_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Ask GitHub now for the state of *project_id*'s open PRs (only *build_id*'s, where given),
    and act on each answer (FR-10); then, where one was found merged, bring the local main forward
    when that is safe (FR-11). Answers what each build was found to be."""
    from . import blocking, project_workspace
    from .db.engine import async_session_factory

    async with async_session_factory() as session:
        builds = [
            build
            for build in await open_pr_builds(session, project_id)
            if build_id is None or build.id == build_id
        ]
        if not builds:
            return []
        try:
            root = (await project_workspace.resolve_project_workspace(session, project_id)).root
        except Exception as exc:  # noqa: BLE001 -- nowhere to ask from; the build says why
            for build in builds:
                build.pr_error = f"the project directory is unavailable: {exc}"[:4000]
            await session.commit()
            return []
        asked = [(build.id, int(build.pr_number)) for build in builds]
        await session.commit()
    found: List[Dict[str, Any]] = []
    for each, number in asked:
        answer = await blocking.run(read_pr, root, number)
        await _apply(each, answer)
        found.append({"build_id": each, **answer})
        if answer["state"] in (DRAFT, READY):
            # CI on the head, where the setting is on and it has not concluded (FR-5).
            await check_ci(each)
    if any(answer["state"] == MERGED for answer in found):
        await bring_main_forward(project_id)
    return found


async def _apply(build_id: str, answer: Dict[str, Any]) -> None:
    """Record GitHub's answer on the build. A merged PR lands each task the build branch carried,
    naming the merge commit; a closed one records them not landed. The build branch is kept, here
    and on GitHub: nothing here deletes a branch (FR-10)."""
    from . import landing_queue
    from .db.engine import async_session_factory
    from .db.models import Build, Project, Task
    from .task_transition_service import _redrain_after_commit

    state = answer.get("state")
    async with async_session_factory() as session:
        build = await session.get(Build, build_id)
        if build is None:
            return
        build.pr_last_asked_at = _now()
        if state is None:
            build.pr_error = (answer.get("error") or "")[:4000] or None
            await session.commit()
            await _broadcast_build(build.project_id, build.id, build.state)
            return
        build.pr_error = None
        build.pr_state = state
        changed: List[str] = []
        if state in (MERGED, CLOSED):
            project = await session.get(Project, build.project_id)
            main_branch = (project.main_branch if project is not None else None) or ""
            merge_commit = answer.get("merge_commit")
            tasks = (await session.execute(select(Task).where(Task.build_id == build.id))).scalars()
            for task in list(tasks):
                if state == MERGED:
                    changed += await _land_in_merged_pr(
                        session, task, build, main_branch, merge_commit
                    )
                    continue
                landing = await landing_queue.latest_landing(session, task.id)
                if landing is None or landing.state != PUSHED:
                    continue
                landing.state = landing_queue.NOT_LANDED
                landing.reason = (
                    f"pull request #{build.pr_number} was closed on GitHub without merging; "
                    f"the build branch {build_branch_name(build.id)} is kept"
                )
                landing.ended_at = _now()
                changed.append(landing.id)
            if state == MERGED and changed:
                from . import main_watch

                if merge_commit:
                    main_watch.note_own_merge(merge_commit)
                _redrain_after_commit(session, build.project_id)
        project_id, build_state = build.project_id, build.state
        await session.commit()
        if changed:
            await landing_queue._announce(session, changed)
    await _broadcast_build(project_id, build_id, build_state)


async def _land_in_merged_pr(
    session: AsyncSession,
    task: Any,
    build: Any,
    main_branch: str,
    merge_commit: Optional[str],
) -> List[str]:
    """*task* of *build*, whose PR merged, reads landed in it when its work was pushed there,
    whatever its later landings recorded (`a-pull-request-build-lands-every-task-without-hand-
    repairs-and-says-truthfully-what-landed`, FR-6). Each landing still `pushed` becomes `landed` in
    place, as before; where a later row followed the push (CI sent it back, a retry, a refused
    attempt), a `landed` row is added after it, so the latest row says landed. A push is a row
    `pushed`, or one sent back after its push (it keeps the pushed commit as `landed_sha`). The
    landing ids changed."""
    from . import landing_queue, task_integration
    from .db.models import TaskLanding
    from .utils import short_id

    ti = task_integration
    rows = list(
        (
            await session.execute(
                select(TaskLanding)
                .where(TaskLanding.task_id == task.id)
                .order_by(TaskLanding.created_at, TaskLanding.id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    if not rows or rows[-1].state == landing_queue.LANDED:
        return []
    pushes = [
        row
        for row in rows
        if row.state == PUSHED or (row.state == landing_queue.SENT_BACK and row.landed_sha)
    ]
    if not pushes:
        return []
    reason = f"merged on GitHub in pull request #{build.pr_number}" + (
        f" as {merge_commit[:12]}" if merge_commit else ""
    )
    changed: List[str] = []
    for row in pushes:
        if row.state == PUSHED:
            row.state, row.landed_sha, row.reason = landing_queue.LANDED, merge_commit, reason
            row.ended_at = _now()
            changed.append(row.id)
    final = rows[-1]
    if final.state != landing_queue.LANDED:
        final = TaskLanding(
            id=f"land-{short_id()}",
            project_id=task.project_id,
            task_id=task.id,
            state=landing_queue.LANDED,
            kind=pushes[-1].kind,
            targets=pushes[-1].targets,
            order_key=time.time(),
            actor_kind=pushes[-1].actor_kind,
            actor=pushes[-1].actor,
            reason=reason,
            landed_sha=merge_commit,
            ended_at=_now(),
        )
        session.add(final)
        changed.append(final.id)
    # One merged integration record per target, carrying GitHub's merge commit: how coverage
    # reads the work as on main, and how the main watch knows the move that brings it here was
    # this merge and not somebody else's.
    for entry in pushes[-1].targets or []:
        landing_queue._record(
            session,
            task,
            ti.IntegrationResult(
                outcome=ti.MERGED,
                commit_sha=entry.get("commit_sha"),
                source_branch=entry.get("branch"),
                target_branch=main_branch,
                merged_sha=merge_commit,
            ),
            final,
        )
    return changed


async def _broadcast_build(project_id: str, build_id: str, state: str) -> None:
    from .sse import sse_manager

    try:
        await sse_manager.broadcast(project_id, "build_updated", {"id": build_id, "state": state})
    except Exception:  # noqa: BLE001
        logger.debug("build broadcast failed", exc_info=True)


async def notice_at_startup() -> int:
    """The Hub started (FR-9): ask, in the background, about every project with an open PR."""
    from .db.engine import async_session_factory

    async with async_session_factory() as session:
        builds = await open_pr_builds(session)
        projects = sorted({build.project_id for build in builds})
        pending = [
            (build.project_id, build.id)
            for build in builds
            if (build.pr_ci or {}).get("state") == CHECK_PENDING
        ]
    for project_id in projects:
        notice(project_id, "the Hub started")
    for project_id, build_id in pending:
        watch_ci(project_id, build_id)  # the interval asks a restart interrupted (FR-5)
    return len(projects)


# --- the local main after a merge (FR-11): the main sync's (`main_sync`) --------------------------

#: The old name of what `main_state` answers.
MainState = main_sync.SyncState


def main_state(
    root: Path,
    remote: str,
    main_branch: str,
    hub_written: Sequence[str] = (),
    *,
    fetch: bool = False,
    move: bool = False,
) -> "main_sync.SyncState":
    """Where the local main stands against the remote's (`main_sync.sync_once`): fetched first
    where *fetch*, and brought in, sent out or merged where *move*. Blocking."""
    return main_sync.sync_once(root, remote, main_branch, hub_written, fetch=fetch, move=move)


async def bring_main_forward(project_id: str) -> Optional["main_sync.SyncState"]:
    """A sync of the project's main (`main_sync.sync`): after a PR is found merged, and Update.
    None where the project does no sync (`main_sync` off, no main branch, or no remote)."""
    return await main_sync.sync(project_id, "a pull request merged")


async def main_behind(project_id: str) -> Optional["main_sync.SyncState"]:
    """Where the project's main stands as last fetched, with no fetch and no move
    (`main_sync.current`). None where the project does no sync."""
    return await main_sync.current(project_id)


# --- CI on the PR's head: recorded, asked for while pending, acted on (FR-4, FR-5, FR-11) --------

#: CI states that need no more asking: every counted check on the head concluded.
_CI_CONCLUDED = frozenset({CHECK_PASSED, CHECK_FAILED, CI_FAILING_ON_MAIN})

#: The CI watches running, one per build: each asks GitHub at the project's interval while the
#: head's counted checks are pending (`watch_ci`). A push while one runs is folded into it.
_watching: Dict[Tuple[int, str], "asyncio.Task[Any]"] = {}
_rewatch: set = set()


async def _sleep(seconds: float) -> None:
    """The wait between asks (a seam: tests run the clock themselves)."""
    await asyncio.sleep(seconds)


def _aware(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is not None and moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


async def _build_landings(session: AsyncSession, build_id: str) -> List[Any]:
    """Each task of the build's latest landing, where it has one."""
    from .db.models import Task
    from .landing_queue import latest_landing

    out = []
    for task in (await session.execute(select(Task).where(Task.build_id == build_id))).scalars():
        landing = await latest_landing(session, task.id)
        if landing is not None:
            out.append(landing)
    return out


async def ci_pushed(session: AsyncSession, build: Any, landing: Any) -> None:
    """*landing* was just pushed as the head of *build*'s PR in a project with the CI setting on:
    CI is pending on that commit, the cutoff counts from now, and an earlier head's result that
    had not concluded is superseded: it can no longer decide anything (FR-4, FR-5). The caller
    commits, then starts the watch (`watch_ci`)."""
    now = _now()
    pending = {
        "state": CHECK_PENDING,
        "head_sha": landing.landed_sha,
        "checks": [],
        "last_asked_at": None,
        "error": None,
    }
    for other in await _build_landings(session, build.id):
        if other.id == landing.id or not other.ci:
            continue
        if other.ci.get("state") not in _CI_CONCLUDED | {CI_SUPERSEDED}:
            other.ci = {**other.ci, "state": CI_SUPERSEDED}
    build.pr_ci, build.pr_ci_pushed_at = pending, now
    landing.ci = dict(pending)


async def check_ci(build_id: str) -> Optional[str]:
    """Read CI on the build's PR head now where it has not concluded there, and act on it
    (`_apply_ci`). Answers CI's state on the build afterwards; None for a build with nothing to
    read (not a PR build, the setting off, nothing pushed, the PR merged or closed)."""
    from . import blocking, project_workspace
    from .builds import LANDING_PULL_REQUEST
    from .db.engine import async_session_factory
    from .db.models import Build, Project

    async with async_session_factory() as session:
        build = await session.get(Build, build_id)
        project = await session.get(Project, build.project_id) if build is not None else None
        if (
            build is None
            or project is None
            or build.landing != LANDING_PULL_REQUEST
            or not project.pr_ci_full_check
            or not build.pr_pushed_sha
            or build.pr_state in (MERGED, CLOSED)
        ):
            return None
        state = (build.pr_ci or {}).get("state")
        # A passed head is read again on every ask while its PR is open (F1146): a check re-run
        # on the same head that fails after the pass is still the head's result. Not on the
        # interval, which stops at a conclusion (FR-5), and not a failure, already sent back.
        if state in _CI_CONCLUDED and state != CHECK_PASSED:
            return state
        try:
            root = (await project_workspace.resolve_project_workspace(session, project.id)).root
        except Exception:  # noqa: BLE001 -- nowhere to ask from; the next ask tries again
            return state
        sha = build.pr_pushed_sha
        main_branch = project.main_branch or "main"
        listed = list(project.pr_ci_check_names or [])
        await session.commit()
    read = await blocking.run(read_ci, root, main_branch, sha, listed)
    return await _apply_ci(build_id, read)


async def _apply_ci(build_id: str, read: Dict[str, Any]) -> Optional[str]:
    """Record *read* (`read_ci`) on the build and its pushed tasks, and act on it. A read of a
    commit a later push replaced only marks that push's result superseded (FR-4). A failure on the
    head that does not also fail on main sends back the latest task pushed, naming each failing
    check, its link and what main said (FR-7, FR-11); a pass, or a failure main shares, rewrites
    the PR, which stays a draft unless every task is pushed and CI passed."""
    from . import landing_queue
    from .db.engine import async_session_factory
    from .db.models import Build, Project, Task
    from .task_transitions import SEND_BACK_DEFECT

    send_back: Optional[Tuple[str, str, str]] = None
    async with async_session_factory() as session:
        build = await session.get(Build, build_id)
        project = await session.get(Project, build.project_id) if build is not None else None
        if build is None or project is None:
            return None
        now = _now().isoformat()
        sha = read.get("head_sha")
        landings = await _build_landings(session, build_id)
        own = [landing for landing in landings if landing.landed_sha == sha]
        previous = (build.pr_ci or {}).get("state")
        if sha != build.pr_pushed_sha:
            for landing in own:
                landing.ci = {**read, "state": CI_SUPERSEDED, "last_asked_at": now}
            await session.commit()
            return CI_SUPERSEDED
        build.pr_last_asked_at = _now()
        if read.get("state") is None:
            build.pr_ci = {**(build.pr_ci or {}), "last_asked_at": now, "error": read.get("error")}
            project_id = build.project_id
            await session.commit()
            await _broadcast_build(project_id, build_id, build.state)
            return previous
        state = read["state"]
        if state == CHECK_PENDING and previous == CI_NOT_FINISHED:
            state = CI_NOT_FINISHED  # past the cutoff: still not finished, asked on actions only
        view = {**read, "state": state, "last_asked_at": now, "error": None}
        build.pr_ci = view
        for landing in own:
            landing.ci = dict(view)
        if state == CHECK_PASSED:
            # Every task pushed in that head reads as checked by CI, naming the commit (FR-6): a
            # task that passed on an earlier head of its own now names this one, which holds it.
            for landing in landings:
                if landing.state == PUSHED:
                    landing.ci = dict(view)
        if state == CHECK_FAILED:
            head = next((landing for landing in own if landing.state == PUSHED), None)
            task = await session.get(Task, head.task_id) if head is not None else None
            if head is not None and task is not None:
                report = ci_report(task.display_id, read, project.main_branch or "main")
                send_back = (head.id, head.batch_id or "", report)
        project_id, build_state = build.project_id, build.state
        await session.commit()
    if send_back is not None:
        landing_id, batch_id, report = send_back
        await landing_queue._send_back(
            landing_id,
            batch_id,
            report,
            SEND_BACK_DEFECT,
            "CI failed on the build's pull request at the commit its push made.",
        )
    elif state != previous and state in _CI_CONCLUDED:
        landing_queue._start(
            project_id,
            _refresh_locked(project_id, build_id),
            f"rewrite the pull request of {build_id} after CI",
        )
    await _broadcast_build(project_id, build_id, build_state)
    return state


async def _ci_plan(build_id: str) -> Optional[Tuple[float, datetime, datetime]]:
    """`(interval seconds, cutoff time, push time)` while CI on the build's PR head is pending and
    the PR is open in a project with the setting on; None when there is nothing to ask for."""
    from .builds import LANDING_PULL_REQUEST
    from .db.engine import async_session_factory
    from .db.models import Build, Project

    async with async_session_factory() as session:
        build = await session.get(Build, build_id)
        project = await session.get(Project, build.project_id) if build is not None else None
        pushed_at = _aware(build.pr_ci_pushed_at) if build is not None else None
        if (
            build is None
            or project is None
            or build.landing != LANDING_PULL_REQUEST
            or not project.pr_ci_full_check
            or build.pr_state in (MERGED, CLOSED)
            or (build.pr_ci or {}).get("state") != CHECK_PENDING
            or pushed_at is None
        ):
            return None
        interval = 60.0 * max(1, int(project.pr_ci_interval_minutes or 2))
        cutoff = timedelta(minutes=max(1, int(project.pr_ci_cutoff_minutes or 60)))
        return interval, pushed_at + cutoff, pushed_at


async def _not_finished(build_id: str, pushed_at: datetime) -> None:
    """The cutoff passed since the push at *pushed_at* with a counted check still unconcluded: the
    build shows CI has not finished, and only slice 1's actions ask again (FR-5)."""
    from .db.engine import async_session_factory
    from .db.models import Build

    async with async_session_factory() as session:
        build = await session.get(Build, build_id)
        if build is None or _aware(build.pr_ci_pushed_at) != pushed_at:
            return
        ci = build.pr_ci or {}
        if ci.get("state") != CHECK_PENDING:
            return
        build.pr_ci = {**ci, "state": CI_NOT_FINISHED}
        for landing in await _build_landings(session, build_id):
            if landing.landed_sha == ci.get("head_sha"):
                landing.ci = {**(landing.ci or {}), "state": CI_NOT_FINISHED}
        project_id, build_state = build.project_id, build.state
        await session.commit()
    await _broadcast_build(project_id, build_id, build_state)


def watch_ci(project_id: str, build_id: str) -> None:
    """Ask GitHub about the build's PR at the project's interval while CI on its head is pending
    (FR-5), in the background. Never waits and never raises; one watch per build, which a later
    push joins rather than starting a second."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    key = (id(loop), build_id)
    running = _watching.get(key)
    if running is not None and not running.done():
        _rewatch.add(key)
        return
    try:
        job = loop.create_task(_watch_logged(project_id, build_id, key))
    except Exception:  # noqa: BLE001
        logger.warning("could not watch CI of %s", build_id, exc_info=True)
        return
    _watching[key] = job

    def _done(finished: "asyncio.Task[Any]") -> None:
        if _watching.get(key) is finished:
            del _watching[key]

    job.add_done_callback(_done)


async def _watch_logged(project_id: str, build_id: str, key: Tuple[int, str]) -> None:
    try:
        await _watch(project_id, build_id, key)
    except Exception:  # noqa: BLE001 -- the next push or action asks again
        logger.warning("watching CI of %s failed", build_id, exc_info=True)


async def _watch(project_id: str, build_id: str, key: Tuple[int, str]) -> None:
    """Each interval, ask GitHub as slice 1's actions do (`ask`, which reads CI while it is
    pending); stop once CI on the head concluded, the PR is merged or closed, or the cutoff passed
    since the push (then the build shows CI has not finished)."""
    while True:
        plan = await _ci_plan(build_id)
        if plan is None:
            if key in _rewatch:  # a push while this was deciding to stop
                _rewatch.discard(key)
                continue
            return
        _rewatch.discard(key)
        interval, deadline, pushed_at = plan
        await _sleep(max(0.0, min(interval, (deadline - _now()).total_seconds())))
        if await _ci_plan(build_id) is None:
            continue
        found = await ask(project_id, build_id)
        if not any(answer["build_id"] == build_id for answer in found):
            await check_ci(build_id)  # no PR open to ask about: CI on the pushed head still counts
        if _now() >= deadline:
            await _not_finished(build_id, pushed_at)


async def settle_ci() -> None:
    """Wait for the CI watches running (tests)."""
    pending = [job for job in _watching.values() if not job.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
