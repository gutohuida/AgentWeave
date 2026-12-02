"""GitHub as a pull-request host, through the user's own GitHub CLI login (`gh`), never a token of
its own (`the-pull-request-host-is-one-interface`, D1-D5).

This is the only Hub code that resolves or runs `gh`, or names a GitHub API path (FR-1). Every call
goes through `gh`, which refuses anything outside `GH_ALLOWED` before it runs (FR-9), so the Hub
cannot merge a PR, approve it, change its base or touch branch protection. `_run_gh` is the
subprocess seam the tests answer for GitHub at.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from .. import traces
from . import base
from .base import (
    CLOSED,
    DRAFT,
    HOST_CLI_MISSING,
    HOST_CLI_NOT_SIGNED_IN,
    MERGED,
    READY,
    CommitChecks,
    Problem,
    RequiredChecks,
)

KEY = "github"
NAME = "GitHub"
CLI = "gh"

#: How long one GitHub CLI call of the readiness check may take.
CHECK_TIMEOUT_SECONDS = 20

#: How long one GitHub CLI call of a landing may take.
NETWORK_TIMEOUT_SECONDS = 180

# `https://github.com/o/r(.git)`, `git@github.com:o/r.git`, `ssh://git@github.com/o/r.git`.
_GITHUB_URL = re.compile(r"^(?:https?://(?:[^@/]+@)?|ssh://(?:[^@/]+@)?|[^@/]+@)github\.com[:/]")

_REPO_IN_URL = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")
# The `owner/repo` at the end of any remote URL, for a remote the setting `github` names whatever
# its host (`the-pull-request-host-is-one-interface`, FR-7).
_REPO_AT_END = re.compile(r"[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")

#: The hostname every `gh` call is addressed to by default, so a github.com remote's calls carry no
#: `--hostname` or `--repo` (FR-2: argument-identical to the calls before hosts existed).
GITHUB_COM = "github.com"


def is_github_url(url: str) -> bool:
    return bool(_GITHUB_URL.match((url or "").strip()))


def github_repo(root: Path, remote: str) -> Optional[str]:
    """`owner/repo` of the GitHub remote *remote* of *root*, or None: on github.com, or on the
    host a remote the setting `github` names really reaches (FR-7)."""
    url = base.remote_url(root, remote) or ""
    found = _REPO_IN_URL.search(url) or (
        _REPO_AT_END.search(url) if base.resolve_hostname(url) else None
    )
    return f"{found.group(1)}/{found.group(2)}" if found else None


def hostname(root: Path, remote: str) -> str:
    """The GitHub hostname *remote* of *root* really reaches (FR-7): github.com for a github.com
    URL, else the URL's own host, or for an SSH alias the `HostName` ssh resolves it to
    (`base.resolve_hostname`). github.com where the remote cannot be read. Recomputed on every
    call."""
    url = base.remote_url(root, remote)
    if not url or is_github_url(url):
        return GITHUB_COM
    return base.resolve_hostname(url) or GITHUB_COM


class _Caller:
    """The `gh` calls of one host member, addressed to the hostname *remote* reaches (D3), which is
    resolved once per member call: unchanged on github.com; elsewhere `gh api` gets `--hostname
    <h>` and a `pr` subcommand `--repo <h>/<owner>/<repo>`."""

    def __init__(self, root: Path, remote: str) -> None:
        self.root = root
        self.host = hostname(root, remote)
        self.repo = github_repo(root, remote) if self.host != GITHUB_COM else None

    def __call__(self, *args: str) -> subprocess.CompletedProcess:
        if self.host != GITHUB_COM and args[:1] == ("api",):
            args = (*args, "--hostname", self.host)
        elif self.host != GITHUB_COM and self.repo:
            args = (*args, "--repo", f"{self.host}/{self.repo}")
        return gh(self.root, *args)


def gh_executable() -> Optional[str]:
    """The GitHub CLI on the Hub's PATH, or None."""
    return shutil.which("gh")


def gh_logged_in(gh: str, host: str = GITHUB_COM) -> bool:
    """Whether the GitHub CLI holds a login for *host* (`gh auth status` exits 0)."""
    try:
        answered = traces.run(
            [gh, "auth", "status", "--hostname", host],
            ok_codes=(0, 1),
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return answered.returncode == 0


def readiness(root: Path, remote: str) -> Optional[Problem]:
    """The GitHub CLI installed, and logged in to the hostname *remote* reaches, checked in that
    order (FR-8, FR-7)."""
    gh = gh_executable()
    if gh is None:
        return Problem(
            HOST_CLI_MISSING,
            "the GitHub CLI (gh) is not installed, or not on the Hub's PATH: PR landing opens "
            "and updates the pull request on GitHub through it",
            KEY,
            CLI,
        )
    host = hostname(root, remote)
    logged_in = gh_logged_in(gh) if host == GITHUB_COM else gh_logged_in(gh, host)
    if not logged_in:
        login = "gh auth login" if host == GITHUB_COM else f"gh auth login --hostname {host}"
        return Problem(
            HOST_CLI_NOT_SIGNED_IN,
            f"the GitHub CLI (gh) is not logged in to {host}: run `{login}`, since PR "
            "landing on GitHub uses your own login",
            KEY,
            CLI,
        )
    return None


# --- the GitHub CLI calls the Hub may make (FR-9) ------------------------------------------------

#: The only `gh` subcommands the Hub issues: open, edit, ready (or return to draft) and read its PR.
#: Merging, reviewing, closing, `gh api` and anything touching branch protection are not here, and
#: `gh` refuses them before anything runs.
GH_ALLOWED = frozenset({("pr", "create"), ("pr", "edit"), ("pr", "ready"), ("pr", "view")})

#: The only `gh api` calls the Hub makes: a GET, with no other argument, of a branch or of the rules
#: that apply to it, to learn its required status checks (`required_checks`). Anything else naming
#: branch protection is refused, even as a read.
_API_READ = re.compile(r"^repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:rules/)?branches/[^\s?#]+$")
#: ... and a GET of one branch's classic protection, nothing below it, to learn whether it requires
#: pull requests (`main_protection`, `local-and-github-main-stay-in-sync` FR-5): a read, which the
#: Hub's promise never to change protection leaves open.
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


#: A hostname `--hostname` and `--repo` may name (FR-7, D5): never github.com, whose calls carry
#: neither, and never anything an option or a path could hide in.
_HOSTNAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?$")
_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _another_host(host: str) -> bool:
    return bool(_HOSTNAME.match(host)) and host.lower() != GITHUB_COM


class RefusedGitHubCallError(ValueError):
    """A `gh` call outside `GH_ALLOWED`, or one that would change the PR's base (FR-9)."""


def check_gh_call(args: Sequence[str]) -> None:
    """Refuse any `gh` call the Hub must never make (FR-9). Raises `RefusedGitHubCallError`. The
    only arguments beyond what github.com's calls carry are a trailing `--hostname <h>` on `gh api`
    and a trailing `--repo <h>/<owner>/<repo>` on a `pr` subcommand, for a hostname other than
    github.com (FR-7, D5)."""
    args = list(args)
    if len(args) >= 4 and args[0] == "api" and args[-2] == "--hostname":
        if not _another_host(str(args[-1])):
            raise RefusedGitHubCallError(f"the Hub never runs `gh api --hostname {args[-1]}`")
        args = args[:-2]
    elif len(args) >= 4 and args[0] == "pr" and args[-2] == "--repo":
        host, _, repo = str(args[-1]).partition("/")
        if not (_another_host(host) and _REPO_NAME.match(repo)):
            raise RefusedGitHubCallError(f"the Hub never runs `gh pr --repo {args[-1]}`")
        args = args[:-2]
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


def _json_of(result: subprocess.CompletedProcess) -> Any:
    return json.loads(result.stdout or "null")


def _gh_json(call: _Caller, path: str) -> Any:
    """One `gh api` GET of *path*, parsed; None where it failed or did not answer JSON."""
    read = call("api", path)
    if read.returncode != 0:
        return None
    try:
        return _json_of(read)
    except ValueError:
        return None


# --- the PR ------------------------------------------------------------------------------------


def _number_of(url: str) -> Optional[int]:
    found = re.search(r"/pull/(\d+)", url or "")
    return int(found.group(1)) if found else None


def sync_pr(
    root: Path,
    remote: str,
    branch: str,
    main_branch: str,
    number: Optional[int],
    state: Optional[str],
    title: str,
    body: str,
    ready: bool,
) -> Dict[str, Any]:
    """Open the PR as a draft where there is none, else rewrite its title and description; then
    ready it or return it to draft as *ready* says. Blocking. Answers `{number, url, state,
    error}`, `error` GitHub's own words where a call failed."""
    out: Dict[str, Any] = {"number": number, "url": None, "state": state, "error": None}
    call = _Caller(root, remote)
    handle, body_file = tempfile.mkstemp(prefix="aw-pr-", suffix=".md")
    with os.fdopen(handle, "w", encoding="utf-8") as written:
        written.write(body)
    try:
        if number is None:
            made = call(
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
            edited = call("pr", "edit", str(number), "--title", title, "--body-file", body_file)
            if edited.returncode != 0:
                out["error"] = f"could not update the pull request: {_gh_error(edited)}"
        if ready and out["state"] != READY:
            done = call("pr", "ready", str(out["number"]))
            if done.returncode == 0:
                out["state"] = READY
            else:
                out["error"] = f"could not mark the pull request ready: {_gh_error(done)}"
        elif not ready and out["state"] == READY:
            done = call("pr", "ready", str(out["number"]), "--undo")
            if done.returncode == 0:
                out["state"] = DRAFT
            else:
                out["error"] = f"could not return the pull request to draft: {_gh_error(done)}"
        return out
    finally:
        with contextlib.suppress(OSError):
            os.unlink(body_file)


def read_pr(root: Path, remote: str, number: int) -> Dict[str, Any]:
    """GitHub's word on PR *number*: `{state, merge_commit, error}`, *state* one of `draft`,
    `ready`, `merged`, `closed`, or None with *error* where it could not be read. Blocking."""

    def failed(error: str) -> Dict[str, Any]:
        return {"state": None, "merge_commit": None, "error": error}

    answered = _Caller(root, remote)(
        "pr", "view", str(number), "--json", "state,isDraft,mergeCommit"
    )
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


# --- the checks that count (`the-pr-s-ci-is-the-full-check`, FR-3) -------------------------------


def required_checks(root: Path, remote: str, branch: str) -> RequiredChecks:
    """The status checks GitHub marks required on *branch*: branch protection's, as the branch
    reads them, and those of every ruleset that applies to it. Two `gh api` GETs; runs the CLI, so
    it is called off the event loop."""
    repo = github_repo(root, remote)
    if repo is None:
        return RequiredChecks([], "the project directory has no GitHub remote")
    quoted = quote(branch, safe="/")
    call = _Caller(root, remote)
    names: List[str] = []
    errors: List[str] = []

    branch_read = call("api", f"repos/{repo}/branches/{quoted}")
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

    rules_read = call("api", f"repos/{repo}/rules/branches/{quoted}")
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


# --- CI's result on a commit (FR-4, FR-11) -------------------------------------------------------

# A check run's conclusion, and a commit status's state, as the Hub's buckets (`judge`).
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


def commit_checks(root: Path, remote: str, ref: str) -> CommitChecks:
    """The check runs and commit statuses on *ref* (a SHA, or a branch for its latest commit): two
    `gh api` GETs. A check run more than once is read at its latest run. Blocking."""
    repo = github_repo(root, remote)
    if repo is None:
        return CommitChecks(error="the project directory has no GitHub remote")
    quoted = quote(ref, safe="")
    call = _Caller(root, remote)
    out = CommitChecks()
    latest: Dict[str, Dict[str, Any]] = {}
    runs, error = _every_page(call, f"repos/{repo}/commits/{quoted}/check-runs", "check_runs")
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
    statuses, error = _every_page(call, f"repos/{repo}/commits/{quoted}/status", "statuses")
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


def _every_page(call: _Caller, path: str, key: str) -> Tuple[List[Any], Optional[str]]:
    """Every entry of *key* in the paged GET of *path*, 100 a page (F1146: one page read alone
    left a counted check past the first 100 pending until the cutoff), or the error that stopped
    it. A page short of 100, or the `total_count` reached, is the last."""
    entries: List[Any] = []
    for page in range(1, COMMIT_READ_MAX_PAGES + 1):
        suffix = "?per_page=100" if page == 1 else f"?per_page=100&page={page}"
        answer = call("api", path + suffix)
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


# --- branch protection for direct landings (`local-and-github-main-stay-in-sync`, FR-5) ----------


def main_protection(root: Path, remote: str, branch: str) -> Optional[str]:
    """Why GitHub does not accept direct pushes to *branch*, or None where it does or cannot say:
    a ruleset applying to it that requires pull requests, or classic branch protection that does.
    Two `gh api` GETs: the rules that apply to the branch (the read `required_checks` already
    makes), then the branch's classic protection, the one protection read `check_gh_call` allows.
    GitHub answers that second read only to a repository admin; a refused or failed read is not a
    refusal, and a push git refuses is classified there instead (D6). Blocking."""
    repo = github_repo(root, remote)
    if repo is None:
        return None
    quoted = quote(branch, safe="/")
    call = _Caller(root, remote)
    rules = _gh_json(call, f"repos/{repo}/rules/branches/{quoted}")
    for rule in rules if isinstance(rules, list) else []:
        if isinstance(rule, dict) and rule.get("type") == "pull_request":
            source = rule.get("ruleset_source") or repo
            return (
                f"a ruleset of {source} requires a pull request for every change to {branch}, "
                "so the Hub cannot push a direct landing there; land this build as a pull "
                "request, or change the ruleset on GitHub"
            )
    protection = _gh_json(call, f"repos/{repo}/branches/{quoted}/protection")
    if isinstance(protection, dict) and isinstance(
        protection.get("required_pull_request_reviews"), dict
    ):
        return (
            f"branch protection on {repo} requires a pull request for every change to {branch}, "
            "so the Hub cannot push a direct landing there; land this build as a pull request, "
            "or change the branch protection on GitHub"
        )
    return None


class GitHubHost:
    """GitHub as a `PullRequestHost`. Each member calls this module's function of the same name at
    call time, so a test patching one (`_run_gh`, `github_repo`, `gh_executable`) is seen."""

    key = KEY
    name = NAME
    cli = CLI

    def recognises(self, url: str) -> bool:
        return is_github_url(url)

    def readiness(self, root: Path, remote: str) -> Optional[Problem]:
        return readiness(root, remote)

    def sync_pr(
        self,
        root: Path,
        remote: str,
        branch: str,
        main_branch: str,
        number: Optional[int],
        state: Optional[str],
        title: str,
        body: str,
        ready: bool,
    ) -> Dict[str, Any]:
        return sync_pr(root, remote, branch, main_branch, number, state, title, body, ready)

    def read_pr(self, root: Path, remote: str, number: int) -> Dict[str, Any]:
        return read_pr(root, remote, number)

    def required_checks(self, root: Path, remote: str, branch: str) -> RequiredChecks:
        return required_checks(root, remote, branch)

    def commit_checks(self, root: Path, remote: str, ref: str) -> CommitChecks:
        return commit_checks(root, remote, ref)

    def main_protection(self, root: Path, remote: str, branch: str) -> Optional[str]:
        return main_protection(root, remote, branch)


HOST = GitHubHost()
