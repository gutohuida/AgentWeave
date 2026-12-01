"""What a pull-request host is to the Hub, and which one a project uses
(`the-pull-request-host-is-one-interface`, D1-D3).

The Hub's landing logic (`pull_requests`) is host-neutral: it decides when a PR is a draft or ready,
what CI's results mean, when to poll, and how a merged PR lands. Everything it has to ask a host --
open or update its PR, read its state, the checks a branch requires, a commit's check results,
whether main refuses direct pushes -- it asks through one `PullRequestHost`, chosen per call by
`select` from the project directory's remotes. A host talks to its service through its own CLI and
the operator's existing sign-in: no host holds or sends a token (FR-10).
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

from .. import traces

#: The project's host setting's values (FR-4): `auto` detects the host from the remote URL.
AUTO = "auto"
HOST_SETTING_VALUES: Tuple[str, ...] = (AUTO, "github")

#: Readiness, checked in this order (FR-8): no remote the selected host recognises, its CLI not
#: installed, its CLI not signed in.
NO_HOST_REMOTE = "no_host_remote"
HOST_CLI_MISSING = "host_cli_missing"
HOST_CLI_NOT_SIGNED_IN = "host_cli_not_signed_in"

#: How long one git call of the selection may take.
CHECK_TIMEOUT_SECONDS = 20

#: A pull request's state as the Hub records it (`read_pr`, `sync_pr`).
DRAFT = "draft"
READY = "ready"
MERGED = "merged"
CLOSED = "closed"


@dataclass(frozen=True)
class Problem:
    """Why PR landing cannot be used in a project, naming the host and the CLI it needs."""

    code: str
    message: str
    host: str = ""
    cli: str = ""

    def detail(self, message: Optional[str] = None) -> Dict[str, str]:
        """The refusal's body: `code`, `message`, `host` and `cli` (FR-8)."""
        return {
            "code": self.code,
            "message": message if message is not None else self.message,
            "host": self.host,
            "cli": self.cli,
        }


@dataclass(frozen=True)
class RequiredChecks:
    """The status checks the host marks required on a branch, and why they could not be read, if
    they could not (`error`; `names` is then whatever the readable half answered)."""

    names: List[str]
    error: Optional[str] = None


@dataclass
class CommitChecks:
    """A host's checks on one commit, each `{name, bucket, url}` with `bucket` one of the Hub's
    (`pass`, `skipping`, `fail`, `cancel`, `pending`); *error* where a read failed, and then
    *results* decide nothing."""

    results: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None


class PullRequestHost(Protocol):
    """A pull-request host, in landing terms (D2). Every member that reaches the host is blocking:
    it runs the host's CLI, so the Hub calls it off the event loop."""

    #: For GitHub: `github`, `GitHub`, `gh`.
    key: str
    name: str
    cli: str

    def recognises(self, url: str) -> bool:
        """Whether a remote URL is on this host."""
        ...

    def readiness(self, root: Path, remote: str) -> Optional[Problem]:
        """Why this host's CLI cannot be used from *root*: not installed, or not signed in."""
        ...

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
        """Open the PR of *branch* against *main_branch* as a draft where *number* is None, else
        rewrite its title and description; then ready it or return it to draft as *ready* says.
        Answers `{number, url, state, error}`."""
        ...

    def read_pr(self, root: Path, remote: str, number: int) -> Dict[str, Any]:
        """`{state, merge_commit, error}`, *state* one of `draft`, `ready`, `merged`, `closed`, or
        None with *error*."""
        ...

    def required_checks(self, root: Path, remote: str, branch: str) -> RequiredChecks:
        """The checks *branch* requires."""
        ...

    def commit_checks(self, root: Path, remote: str, ref: str) -> CommitChecks:
        """Each check's result on *ref* (a SHA, or a branch for its latest commit)."""
        ...

    def main_protection(self, root: Path, remote: str, branch: str) -> Optional[str]:
        """Why the host refuses direct pushes to *branch*, or None where it does not or cannot
        say."""
        ...


@dataclass(frozen=True)
class Selected:
    """The host a project's PRs are on, the remote that reaches it, and that remote's hostname."""

    host: PullRequestHost
    remote: str
    hostname: str


def _known() -> Sequence[PullRequestHost]:
    from . import github

    return (github.HOST,)


#: The hosts the Hub knows, in the order `auto` asks them (a seam: a test registers a fake here).
HOSTS: Sequence[PullRequestHost] = ()


def hosts() -> Sequence[PullRequestHost]:
    return HOSTS or _known()


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return traces.run(
        ["git", *args],
        ok_codes=(0, 1, 2, 128),
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=CHECK_TIMEOUT_SECONDS,
    )


def remotes(root: Path) -> List[Tuple[str, str]]:
    """`(name, url)` of each remote of *root*, `origin` first, then git's order; none where the
    directory is not a repository."""
    try:
        listed = _git(root, "remote")
    except (OSError, subprocess.SubprocessError):
        return []
    if listed.returncode != 0:
        return []
    names = [line.strip() for line in (listed.stdout or "").splitlines() if line.strip()]
    names.sort(key=lambda name: name != "origin")
    out: List[Tuple[str, str]] = []
    for name in names:
        try:
            url = _git(root, "remote", "get-url", name)
        except (OSError, subprocess.SubprocessError):
            continue
        if url.returncode == 0:
            out.append((name, (url.stdout or "").strip()))
    return out


def remote_url(root: Path, remote: str) -> Optional[str]:
    """The URL of *remote* in *root*, or None."""
    try:
        url = _git(root, "remote", "get-url", remote)
    except (OSError, subprocess.SubprocessError):
        return None
    return (url.stdout or "").strip() if url.returncode == 0 else None


_URL_HOST = re.compile(r"^(?:[a-z][a-z0-9+.-]*://)(?:[^@/]+@)?(?P<host>[^:/]+)", re.IGNORECASE)
_SCP_HOST = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):")


def hostname_of(url: str) -> str:
    """The host an HTTPS, `ssh://` or scp-style remote URL names; `""` for a local path."""
    url = (url or "").strip()
    found = _URL_HOST.match(url) or _SCP_HOST.match(url)
    return found.group("host") if found else ""


_SCP_ALIAS = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):(?!//)")
_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
_SSH_HOSTNAME = re.compile(r"^hostname\s+(?P<host>\S+)\s*$", re.IGNORECASE | re.MULTILINE)


def _ssh_g(alias: str) -> Optional[subprocess.CompletedProcess]:
    """`ssh -G alias`: the configuration ssh would use for *alias*, read without connecting (a
    seam: tests answer for ssh here). None where ssh cannot be run."""
    try:
        return traces.run(
            ["ssh", "-G", alias],
            ok_codes=(0, 255),
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def resolve_hostname(url: str) -> str:
    """The host a remote URL really reaches (FR-7): an HTTPS or `ssh://` URL's own host; for a
    scp-style `git@alias:o/r`, the `HostName` ssh resolves *alias* to (`ssh -G`, which only reads
    configuration), or *alias* itself where ssh says nothing. `""` for a local path. Recomputed on
    every call, so an edited ssh config is seen at the next one."""
    url = (url or "").strip()
    found = _URL_HOST.match(url)
    if found:
        return found.group("host")
    scp = None if _DRIVE_PATH.match(url) else _SCP_ALIAS.match(url)
    if not scp:
        return ""
    alias = scp.group("host")
    if alias.startswith("-"):
        return alias  # never handed to ssh as an option
    answered = _ssh_g(alias)
    if answered is not None and answered.returncode == 0:
        named = _SSH_HOSTNAME.search(answered.stdout or "")
        if named:
            return named.group("host")
    return alias


def _no_remote(root: Path, candidates: Sequence[PullRequestHost]) -> Problem:
    names = " or ".join(host.name for host in candidates)
    clis = " or ".join(f"`{host.cli}`" for host in candidates)
    return Problem(
        NO_HOST_REMOTE,
        f"the project directory {root} has no {names} remote: PR landing pushes the build "
        f"branch to {names} and opens its pull request through {clis}, so a remote pointing at "
        f"{names} has to exist first",
        ",".join(host.key for host in candidates),
        ",".join(host.cli for host in candidates),
    )


def host_for(setting: str) -> PullRequestHost:
    """The host an explicit setting names (`github`). Raises `ValueError` for any other value."""
    for host in (*hosts(), *_known()):
        if host.key == setting:
            return host
    raise ValueError(f"unknown pull-request host setting {setting!r}")


def select(root: Path, setting: str = AUTO) -> Selected | Problem:
    """The host *root*'s pull requests are on (D3), or the `no_host_remote` problem. With `auto`
    each known host is asked whether it recognises a remote's URL, trying `origin` first, then the
    others in git's order (FR-6). With an explicit host (`github`), `origin`, else the first remote
    git lists, is that host's remote whatever its URL, at the hostname it really reaches
    (`resolve_hostname`, FR-7). Recomputed on every call: nothing is cached. Blocking."""
    if setting != AUTO:
        host = host_for(setting)
        for name, url in remotes(root)[:1]:
            hostname = resolve_hostname(url)
            if hostname:
                return Selected(host, name, hostname)
        return _no_remote(root, [host])
    candidates = list(hosts())
    for name, url in remotes(root):
        for host in candidates:
            if host.recognises(url):
                return Selected(host, name, hostname_of(url))
    return _no_remote(root, candidates)


def readiness(root: Path, setting: str = AUTO) -> Optional[Problem]:
    """What stops a build landing as a pull request from *root*, or None when it can: a remote the
    selected host recognises, its CLI installed, and signed in, checked in that order (FR-8).
    Blocking: called off the event loop (`blocking.run`)."""
    selected = select(root, setting)
    if isinstance(selected, Problem):
        return selected
    return selected.host.readiness(root, selected.remote)
