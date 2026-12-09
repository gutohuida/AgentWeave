"""Per-agent workspace isolation via git worktrees (task 5, design.md Decision 7).

*Why worktrees, not locks* (Decision 7): in a shared working directory there is no
merge — two agents editing one folder produce a **lost update**, not a conflict. A
worktree does not remove that risk, it converts a silent loss into a visible,
resolvable conflict. Each writing agent gets its own worktree on its own branch
(``agentweave/<agent>``), sharing the primary checkout's object database. An agent
declared ``read_only`` in its config (new key, task 5.2) never gets one and shares the
primary checkout directly instead.

That conversion needs a repository, so it is available rather than unconditional. A
project directory that is not a git repository has no isolation to offer and gets none:
its writing agents run in the project directory itself rather than being refused
(``resolve_agent_workspace``, and see ``2026-08-12-run-without-a-git-repository``). Two
of them can then lose each other's updates — accepted deliberately, because the only
mechanism for converting that into a conflict is the repository that is absent, and the
alternatives are refusing the operator's project or serialising it. The posture is
stated to the agent in its turn context and to the operator in its workspace report;
what is *not* done is creating a repository to satisfy an invariant nobody asked for.

Every git call here is plumbing or a narrowly-scoped porcelain command run against an
explicit ``cwd`` — never the Hub process's own working directory implicitly, and never
anything that touches the *primary* checkout's index or HEAD (matching the convention
`src/agentweave/transport/git.py` already established for the same reason: a linked
worktree is a live, independent working copy, and the primary checkout must stay
whatever the operator/CI left it as).

This module is deliberately independent of any DB/session layer — it only needs a repo
root, an agent name, and (for the read-only decision) that agent's already-resolved
config dict, the same shape `launchability.get_agent_config` already returns.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import stat
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from . import traces
from .repo_hygiene import seed_repo_excludes
from .subprocess_windows import no_console_kwargs

logger = logging.getLogger(__name__)

BRANCH_PREFIX = "agentweave/"

#: Who the Hub commits as when it creates a commit itself — a worktree snapshot, or the merge that
#: integrates approved work.
#:
#: Supplied explicitly on every such commit, never relied upon from configuration. A project the
#: operator has not configured an identity in is an ordinary project, and git refuses to commit
#: there at all; without this the Hub can create an agent's snapshot and then fail to merge it,
#: which is exactly what happened on the first real run of the integration path.
COMMIT_IDENTITY = ("AgentWeave", "agentweave@localhost")

# Directories worth symlinking into a fresh worktree rather than reinstalling
# (task 5.2) — kept small and explicit. Extend only for directories that are both
# expensive to regenerate and safe to share read-only across concurrent worktrees.
SHARED_DEPENDENCY_DIRS = ("node_modules", ".venv", "venv")

#: Task branches are nested one segment deeper than agent branches. See `task_branch_name`.
TASK_BRANCH_PREFIX = BRANCH_PREFIX + "task/"

_GIT_TIMEOUT_SECONDS = 30
#: `git worktree add` writes every tracked file of the checkout, which on a large repository on
#: Windows (thousands of files, a scanning antivirus) runs past `_GIT_TIMEOUT_SECONDS`: a flow's
#: task checkout was killed at 30 s on 2026-11-21 and git finished on its own moments later.
_WORKTREE_ADD_TIMEOUT_SECONDS = 300
#: F1197: an `index.lock` in a review checkout's own git dir at least this old is stale. No git the
#: Hub starts there outlives `_WORKTREE_ADD_TIMEOUT_SECONDS` (it is killed at it, which is how such a lock
#: is left behind), and `ensure_review_checkout` runs serialized with every other worktree change
#: while the reviewer has no turn running, so nothing of the Hub's can be holding it.
STALE_INDEX_LOCK_SECONDS = _WORKTREE_ADD_TIMEOUT_SECONDS
_AGENT_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
#: Restated by the CLI as `RESERVED_AGENT_NAMES` (`src/agentweave/constants.py`); change together.
#: `operator` is `schemas.messages.OPERATOR_SENDER` (F415): an agent of that name would be hidden
#: from the roster's activity fallback and `agents_active`, and its messages read as the operator's.
_RESERVED_AGENT_NAMES = {
    "user": "it names the human operator",
    "operator": (
        "the Hub sends the operator's own messages as 'operator' and leaves that name out of the "
        "agent roster"
    ),
}
_TASK_ID_RE = re.compile(r"^task-[0-9a-f]{1,64}$")


class GitCommandError(RuntimeError):
    """A git subprocess exited non-zero when the caller required success."""

    def __init__(self, args: List[str], returncode: int, stderr: str) -> None:
        self.git_args = args
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {stderr.strip()}")


class IsolationUnavailableError(RuntimeError):
    """A writing agent cannot be given the isolated checkout the spec requires."""


class CheckoutLockedError(IsolationUnavailableError):
    """An `index.lock` in one of the Hub's own checkouts blocks it, and the Hub may not clear it.

    Carries the lock's path so the refusal, and the stall raised for it, name the file to remove.
    """

    def __init__(self, lock: Path, detail: str) -> None:
        self.lock = lock
        super().__init__(detail)


class ReviewCheckoutLockedError(CheckoutLockedError):
    """A review checkout's `index.lock` blocks re-pointing it, and it is not stale enough to clear."""


class ReviewCommitUnavailableError(RuntimeError):
    """The commit a review turn was asked to check out is not in this repository.

    A stated refusal rather than a guess. A reviewer pointed at the wrong tree reports a verdict
    about code nobody wrote, which is worse than no review at all.
    """


#: The `git worktree` subcommands that add or delete entries under `.git/worktrees/`. Git does not
#: guard that directory against itself: a `prune` or a `remove` running beside an `add` deletes the
#: entry the add is still writing, or the empty directory it is about to write into, and two adds at
#: once fail the same way -- `failed to read .git/worktrees/<name>/commondir`, `could not create
#: directory of '.git/worktrees/<name>'` (a check run on CI, 2026-12-06). The Hub runs these from
#: agents' turns, check runs, landings and probes at once, so each holds its repository's lock.
_WORKTREE_ADMIN = frozenset({"add", "move", "prune", "remove", "repair"})
_worktree_admin_locks: Dict[str, threading.Lock] = {}
_worktree_admin_locks_guard = threading.Lock()


@contextlib.contextmanager
def worktree_admin(cwd: "Path | str", args: Sequence[str]) -> Iterator[None]:
    """Hold *cwd*'s repository lock while *args* is a `git worktree` subcommand that changes
    `.git/worktrees/`; any other git command runs without it. Every `git worktree` call the Hub
    makes runs from the repository root, so the root's path is the key."""
    if len(args) < 2 or args[0] != "worktree" or args[1] not in _WORKTREE_ADMIN:
        yield
        return
    key = os.path.normcase(os.path.abspath(str(cwd)))
    with _worktree_admin_locks_guard:
        lock = _worktree_admin_locks.setdefault(key, threading.Lock())
    with lock:
        yield


def _run_git(
    cwd: Path,
    *args: str,
    check: bool = True,
    ok_codes: Sequence[int] = (0,),
    timeout: Optional[float] = None,
) -> subprocess.CompletedProcess:
    with worktree_admin(cwd, args):
        result = traces.run(
            ["git", "-c", "core.quotepath=off", *args],
            ok_codes=ok_codes,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            # Read at the call, not bound as the default, so the suite's raised limit reaches it.
            timeout=_GIT_TIMEOUT_SECONDS if timeout is None else max(timeout, _GIT_TIMEOUT_SECONDS),
            **no_console_kwargs(),
        )
    if check and result.returncode != 0:
        raise GitCommandError(list(args), result.returncode, result.stderr)
    return result


def is_git_repo(path: Path) -> bool:
    """Best-effort check: is *path* a usable git working tree?

    Read-only agents do not need this check. A writing agent fails closed when it is
    false because sharing the primary directory would violate workspace isolation.
    """
    from . import binaries, git_facts

    if binaries.which("git") is None or not path.exists():
        return False

    def _ask() -> bool:
        try:
            result = traces.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=path,
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_SECONDS,
                **no_console_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0 and result.stdout.strip() == "true"

    # A directory found to be a work tree is remembered while it exists (D4); "not a repository"
    # never is, so a project that becomes one is seen at once.
    return git_facts.fact(
        ("git-repo", git_facts.root_key(path)), _ask, keep=lambda answer: answer is True
    )


def is_reserved_agent_name(name: str) -> bool:
    """Whether *name* is a reserved name no agent can ever hold, checked case-insensitively."""
    return name.lower() in _RESERVED_AGENT_NAMES


def validate_agent_name(agent: str) -> None:
    """Reject names that cannot safely become both a path component and git ref suffix, and the
    names the Hub already gives someone who is not an agent."""
    if not _AGENT_NAME_RE.fullmatch(agent):
        raise ValueError(
            "invalid agent name; expected 1-32 letters, digits, underscores, or hyphens"
        )
    reason = _RESERVED_AGENT_NAMES.get(agent.lower())
    if reason:
        raise ValueError(f"reserved agent name '{agent}': {reason}; choose another name")


def worktree_root(repo_root: Path) -> Path:
    return repo_root / ".agentweave" / "worktrees"


def worktree_path(repo_root: Path, agent: str) -> Path:
    validate_agent_name(agent)
    return worktree_root(repo_root) / agent


def branch_name(agent: str) -> str:
    validate_agent_name(agent)
    return f"{BRANCH_PREFIX}{agent}"


def validate_task_id(task_id: str) -> None:
    """Reject ids that cannot safely become both a path component and a git ref suffix.

    Its own validator rather than a reuse of `validate_agent_name` (design D6): the two accept
    different shapes for different reasons, and a task id is `task-` followed by hex because
    that is what `short_id()` produces (`spec_tasks.py`, `api/v1/tasks.py`) — an id the product
    did not mint is not a task id this module will provision a checkout for.

    Lowercase only, deliberately. Two ids differing solely in case are two distinct git refs but
    a single directory on Windows and macOS, so accepting both would let one task's checkout be
    handed to another.
    """
    if not _TASK_ID_RE.fullmatch(task_id):
        raise ValueError(
            "invalid task id; expected 'task-' followed by 1-64 lowercase hexadecimal digits"
        )


def task_root(repo_root: Path) -> Path:
    return repo_root / ".agentweave" / "tasks"


def task_worktree_path(repo_root: Path, task_id: str) -> Path:
    """Where *task_id*'s work happens (design D1). Pure — provisions nothing."""
    validate_task_id(task_id)
    return task_root(repo_root) / task_id


#: What a replacement checkout appends to the task's own path: `-2`, `-3`, ... (D2 of
#: `a-pull-request-build-lands-every-task-without-hand-repairs-...`, FR-11).
_REPLACEMENT_SUFFIX_RE = re.compile(r"^-([2-9]|[1-9][0-9]+)$")


def _replacement_checkout(repo_root: Path, task_id: str) -> Optional[Path]:
    """A replacement checkout of *task_id*'s branch registered beside its own path, if there is one.

    Made when the task's own folder was left behind with tracked files differing from its branch
    (FR-11): that folder is never touched, so the checkout lives at the path with `-<n>` appended,
    and every later turn has to find it there rather than reading the old folder again.
    """
    own = task_worktree_path(repo_root, task_id).absolute()
    expected_ref = f"refs/heads/{task_branch_name(task_id)}"
    try:
        records = _worktree_records(repo_root)
    except (GitCommandError, OSError, subprocess.SubprocessError):
        return None
    for record in records:
        if record.get("branch") != expected_ref or "prunable" in record:
            continue
        registered = Path(record.get("worktree", "")).absolute()
        if registered.parent != own.parent:
            continue
        # Compared as Paths so Windows' case-insensitivity applies to the name as it does to the
        # parent; only the suffix after the task's own name is matched textually.
        head = registered.name[: len(own.name)]
        if Path(head) == Path(own.name) and _REPLACEMENT_SUFFIX_RE.match(
            registered.name[len(own.name) :]
        ):
            return registered
    return None


def task_checkout_path(repo_root: Path, task_id: str) -> Path:
    """Where *task_id*'s checkout is: a replacement beside its own path when one is registered
    (FR-11), its own path otherwise. Asks git, unlike `task_worktree_path`; provisions nothing."""
    return _replacement_checkout(repo_root, task_id) or task_worktree_path(repo_root, task_id)


def task_branch_name(task_id: str) -> str:
    """The branch *task_id*'s work lives on. Pure.

    The `task/` segment is not cosmetic (design D6). `_AGENT_NAME_RE` accepts `task-ab12cd34ef56`
    as an agent name, so `agentweave/<task-id>` would be indistinguishable from that agent's own
    branch; `/` is not in the agent name character class, which makes the two namespaces disjoint
    by construction rather than by luck.
    """
    validate_task_id(task_id)
    return f"{TASK_BRANCH_PREFIX}{task_id}"


#: A chat's own branch (`one-profile-runs-many-turns-at-once-on-different-tasks`, FR-13, D6).
#: Top-level, like `mend/`: git refuses `agentweave/<agent>/<thread>` while `agentweave/<agent>`
#: exists, and an agent named `task` would collide with `agentweave/task/<id>`.
THREAD_BRANCH_PREFIX = "thread/"
_THREAD_ID_RE = re.compile(r"^conv-[0-9a-f]{1,64}$")


def validate_thread_id(thread: str) -> None:
    """Reject a thread name that cannot safely be both a path component and a ref segment.

    A thread is named by its conversation's lineage, which the Hub mints as `conv-` and hex
    (`conversations.new_conversation`); lowercase only, for `validate_task_id`'s reason.
    """
    if not _THREAD_ID_RE.fullmatch(thread):
        raise ValueError(
            "invalid thread; expected 'conv-' followed by 1-64 lowercase hexadecimal digits"
        )


def thread_root(repo_root: Path) -> Path:
    return repo_root / ".agentweave" / "threads"


def thread_worktree_path(repo_root: Path, agent: str, thread: str) -> Path:
    """Where *agent*'s chat *thread* works when it has a worktree of its own. Pure.

    One level, `.agentweave/threads/<thread>`, like the task and review roots, so everything that
    walks a checkout root's children (`project_lifecycle._repair_checkout_registrations`) finds it.
    A thread belongs to one agent, whose name its branch carries.
    """
    validate_agent_name(agent)
    validate_thread_id(thread)
    return thread_root(repo_root) / thread


def thread_branch_name(agent: str, thread: str) -> str:
    """`thread/<agent>/<thread>`, the branch a chat with its own worktree commits to. Pure."""
    validate_agent_name(agent)
    validate_thread_id(thread)
    return f"{THREAD_BRANCH_PREFIX}{agent}/{thread}"


def review_root(repo_root: Path) -> Path:
    return repo_root / ".agentweave" / "reviews"


def review_run_path(repo_root: Path, agent: str, run_id: str) -> Path:
    """Where one review *run* of *agent* checks the work out, while the project's parallel switch
    is on (FR-8): two concurrent reviews by one agent cannot share `review_path`, which each would
    re-point under the other. `<agent>.<run>`: `.` is in neither an agent name nor a run id, so it
    can never be another agent's `review_path`. Pure; released when the run ends.
    """
    validate_agent_name(agent)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_id):
        raise ValueError("invalid run id for a review checkout")
    return review_root(repo_root) / f"{agent}.{run_id}"


def is_review_run_checkout(repo_root: Path, path: Path) -> bool:
    """Whether *path* is a per-run review checkout (`review_run_path`). Pure."""
    try:
        return path.resolve().parent == review_root(repo_root).resolve() and "." in path.name
    except OSError:
        return False


def review_path(repo_root: Path, agent: str) -> Path:
    """Where *agent* reviews someone else's work (design D3).

    Keyed by the **reviewing** agent, not by the commit, task or evidence, because that is what
    makes the set bounded: one directory per agent forever, re-pointed with `git checkout --detach`
    at each review. Only one run per agent can be live at a time, so one is provably enough. Keying
    by anything else grows without limit and reintroduces a cleanup problem.

    Pure, like `worktree_path`, and validated the same way — an agent name that cannot safely become
    a path component is refused here rather than at the git call.
    """
    validate_agent_name(agent)
    return review_root(repo_root) / agent


def is_writing_agent(config: Dict[str, Any]) -> bool:
    """Isolation is the default; sharing the primary checkout is the opt-in
    (Decision 7's own mitigation: "isolate only agents that *write*").
    """
    return not bool(config.get("read_only"))


@dataclass(frozen=True)
class DependencyLinkFailure:
    """One shared dependency directory that could not be linked into a checkout (F567)."""

    name: str
    reason: str


# The failures of the newest link attempt for each checkout, by path. Provisioning returns a path,
# not a report, and the paths that provision are many; the trigger asks for the outcome once the
# checkout it is about to run in exists. Replaced on every attempt, so a link that now succeeds
# clears its entry.
_link_failures: Dict[str, List[DependencyLinkFailure]] = {}


def link_failures_of(workspace: Path) -> List[DependencyLinkFailure]:
    """The failures the newest link attempt into *workspace* returned, `[]` where it has none."""
    return list(_link_failures.get(str(workspace), ()))


def shared_dependency_link_failures(
    repo_root: Path, workspace: Path
) -> List[DependencyLinkFailure]:
    """The shared directories the project has and *workspace* lacks, with why when the Hub knows.

    Read from the disk rather than from the attempt alone: an existing checkout is never re-linked,
    so the attempt that failed may have been in an earlier turn, or before a Hub restart. A
    directory the operator has since installed into the checkout is no longer missing.
    """
    if workspace == repo_root:
        return []
    remembered = {f.name: f.reason for f in _link_failures.get(str(workspace), ())}
    failures: List[DependencyLinkFailure] = []
    for name in shared_dependency_directories(repo_root):
        source = repo_root / name
        if not source.is_dir() or source.is_symlink():
            continue
        target = workspace / name
        if not target.parent.is_dir():
            continue  # the checkout has no such directory, so it has nowhere to want one
        if os.path.lexists(target):
            continue
        failures.append(
            DependencyLinkFailure(
                name=name, reason=remembered.get(name, "the link was never created")
            )
        )
    return failures


def dependency_link_failure_sentence(failures: Sequence[DependencyLinkFailure]) -> str:
    """What the operator and the agent are told for a failed link: what, why, and what to do (F567)."""
    names = ", ".join(f"`{f.name}`" for f in failures)
    reasons = "; ".join(f"{f.name}: {f.reason}" for f in failures)
    return (
        f"The shared dependency directory {names} could not be linked into this checkout "
        f"({reasons}), so it is missing here and builds or tests that need it will fail for that "
        "reason, not because of the work. To fix it: let this account create symbolic links "
        "(on Windows, turn on Developer Mode or run the Hub with administrator rights), or "
        "install the dependencies inside this checkout (for example `npm install`)."
    )


_NESTED_DEPENDENCY_DEPTH = 3


def shared_dependency_directories(repo_root: Path) -> List[str]:
    """The dependency directories worth linking, relative to the project root, POSIX-spelled.

    `SHARED_DEPENDENCY_DIRS` at the root, and `node_modules` beside each tracked `package.json` up
    to three directories deep (`hub/ui/node_modules`): the root list alone never linked a nested
    one, and agents made their own links by hand. Whether a directory exists is for the caller.
    """
    names = list(SHARED_DEPENDENCY_DIRS)
    try:
        listed = _run_git(repo_root, "ls-files", "-z", "--", "*package.json", check=False)
    except (OSError, subprocess.SubprocessError):
        return names
    if listed.returncode != 0:
        return names
    for tracked in sorted(listed.stdout.split("\0")):
        parts = tracked.split("/")
        if parts[-1] != "package.json" or not 1 < len(parts) <= _NESTED_DEPENDENCY_DEPTH + 1:
            continue
        if "node_modules" in parts:
            continue
        names.append("/".join([*parts[:-1], "node_modules"]))
    return names


def _make_junction(source: Path, link: Path) -> None:
    """A directory junction at *link* to *source*. Needs no privilege on NTFS; Windows only.

    Raises `OSError` where it cannot be made, including everywhere that is not Windows.
    """
    if os.name != "nt":
        raise OSError("directory junctions exist only on Windows")
    try:
        import _winapi

        _winapi.CreateJunction(str(source), str(link))
        return
    except (ImportError, AttributeError, OSError) as exc:
        failure = exc
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(source)],
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        **no_console_kwargs(),
    )
    if result.returncode != 0:
        raise OSError(f"{failure}; mklink /J: {(result.stdout + result.stderr).strip()}")


#: Windows reparse tags that name a directory link: a symbolic link and a junction (mount point).
_LINK_REPARSE_TAGS = frozenset({0xA000000C, 0xA0000003})


def is_link(path: Path | str) -> bool:
    """Whether *path* is itself a symbolic link or a Windows junction, without following it.

    `os.path.islink` is false for a junction on Python 3.11, which is how `shutil.rmtree` and git
    both walked into one (F1038).
    """
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS


def _unlink(path: Path | str) -> None:
    """Remove a link and nothing it points at: `rmdir` for a directory link on Windows."""
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)


def _entry_is_link(entry: "os.DirEntry[str]") -> bool:
    """`is_link` for a directory entry, answered from what the listing already read: a worktree
    that holds a real `node_modules` has tens of thousands of entries, and a `stat` apiece would
    be the cost of every release."""
    if entry.is_symlink():
        return True
    if os.name != "nt":
        return False
    try:
        return getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0) in _LINK_REPARSE_TAGS
    except OSError:
        return False


def remove_links_in(root: Path) -> List[Path]:
    """Remove every symbolic link and junction in the tree at *root*, following none of them.

    Run before any removal of a worktree: git (and `shutil.rmtree` on a junction) delete through a
    link, so a link an agent made to a shared `node_modules`, a `.venv` or anything else empties
    what it points at (F1038). A link may point anywhere, whoever made it. If *root* is itself a
    link it is the one thing removed. Returns the links that **could not** be removed -- the caller
    must not remove the tree while any remain.
    """
    stuck: List[Path] = []
    if is_link(root):
        try:
            _unlink(root)
        except OSError:
            stuck.append(Path(root))
        return stuck
    pending = [os.fspath(root)]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as scanned:
                entries = list(scanned)
        except OSError:
            continue
        for entry in entries:
            if _entry_is_link(entry):
                try:
                    _unlink(entry.path)
                except OSError:
                    logger.warning("could not remove the link %s", entry.path, exc_info=True)
                    stuck.append(Path(entry.path))
            elif entry.is_dir(follow_symlinks=False):
                pending.append(entry.path)
    return stuck


class LinkRemovalError(OSError):
    """A link inside a worktree could not be removed, so the worktree was not."""


def remove_worktree(
    repo_root: Path, path: Path, *, check: bool = True, fallback: bool = False
) -> subprocess.CompletedProcess:
    """Remove a worktree the Hub created, leaving whatever its links point at untouched (D1).

    Links first, then `git worktree remove --force`; with *fallback*, a directory git left behind
    is deleted by hand, after the links are gone again (a link can appear while git works). With
    *check*, git's failure raises `GitCommandError`, as the callers always did. A link that cannot
    be removed stops the removal with `LinkRemovalError`: leaving the worktree is the safe outcome.
    """
    stuck = remove_links_in(path)
    if stuck:
        raise LinkRemovalError(
            f"not removing {path}: the link {stuck[0]} inside it could not be removed, and "
            "removing the worktree would follow it"
        )
    result = _run_git(repo_root, "worktree", "remove", "--force", str(path), check=check)
    if fallback and path.exists():
        if remove_links_in(path):
            raise LinkRemovalError(f"not deleting {path}: a link inside it could not be removed")
        shutil.rmtree(path, ignore_errors=True)
    return result


def _symlink_shared_dependencies(repo_root: Path, worktree: Path) -> List[DependencyLinkFailure]:
    """Link the project's expensive dependency directories into *worktree*.

    A failed link does not fail provisioning (a Windows account without Developer Mode or
    administrator rights cannot create symlinks, and refusing every turn there was a total outage),
    but it is returned, so the run and the agent can be told (F567). Where a symbolic link is
    refused a directory junction is made instead, which needs no privilege; only a failure of both
    is reported.
    """
    failures: List[DependencyLinkFailure] = []
    for name in shared_dependency_directories(repo_root):
        source = repo_root / name
        if not source.is_dir() or source.is_symlink():
            continue
        target = worktree / name
        if not target.parent.is_dir() or os.path.lexists(target):
            continue
        try:
            target.symlink_to(source, target_is_directory=True)
        except OSError as exc:
            # An account without the symlink privilege (F567) can still make a directory junction.
            # The Hub makes the link itself so it is a link the Hub knows to remove without
            # following (`remove_links_in`); an agent left to make its own is how F1038 happened.
            try:
                _make_junction(source, target)
            except OSError as junction_exc:
                logger.info(
                    "Could not link %s into %s's worktree: %s (junction: %s)",
                    name,
                    worktree,
                    exc,
                    junction_exc,
                )
                failures.append(DependencyLinkFailure(name=name, reason=str(exc)))
    if failures:
        _link_failures[str(worktree)] = failures
    else:
        _link_failures.pop(str(worktree), None)
    return failures


def _registered_worktree_record(repo_root: Path, path: Path) -> Optional[Dict[str, str]]:
    """Return git's own porcelain record for the worktree registered at *path*, if any.

    Whole record rather than just the branch, because a **review** checkout is detached and so has
    no `branch` line at all — `detached` appears instead, with no value. A helper that could only
    answer "which branch" therefore could not tell an unregistered path from a registered detached
    one, and both callers below need that distinction.

    Path comparison is `absolute()`, deliberately not `resolve()`: following symlinks here would let
    an aliased path answer for a directory git does not actually track there.
    """
    expected_path = path.absolute()
    for record in _worktree_records(repo_root):
        registered_path = record.get("worktree")
        if registered_path and Path(registered_path).absolute() == expected_path:
            return record
    return None


def _worktree_records(repo_root: Path) -> List[Dict[str, str]]:
    """Every record `git worktree list --porcelain` prints, as key/value dictionaries."""
    result = _run_git(repo_root, "worktree", "list", "--porcelain")
    records: List[Dict[str, str]] = []
    record: Dict[str, str] = {}
    for raw_line in [*result.stdout.splitlines(), ""]:
        line = raw_line.strip()
        if line:
            key, _, value = line.partition(" ")
            record[key] = value
            continue
        if record:
            records.append(record)
        record = {}
    return records


def _registered_worktree_branch(repo_root: Path, path: Path) -> Optional[str]:
    """Return the branch registered at *path*, without following path aliases."""
    record = _registered_worktree_record(repo_root, path)
    return record.get("branch") if record is not None else None


def existing_worktree(repo_root: Path, agent: str) -> Optional[Path]:
    """*agent*'s checkout if git really tracks one there, and `None` otherwise.

    **Provisions nothing.** This answers a question on read paths — "where is this agent's work?" —
    and a read path that creates a checkout as a side effect of being asked is a read path that
    changes what it was measuring.

    **The directory existing is not the question, and testing it is a trap.** A git command run with
    `cwd` set to a directory git does not track walks *up* to the enclosing repository and answers
    about that instead. So an empty or abandoned `.agentweave/worktrees/<agent>` would yield the
    project checkout's own HEAD while looking like a checked and passing case — which is exactly the
    defect this function exists to prevent, reintroduced behind a plausible guard. The registered
    branch is what settles it.
    """
    try:
        path = worktree_path(repo_root, agent)
    except ValueError:
        return None
    if not path.is_dir() or path.is_symlink():
        return None
    try:
        registered = _registered_worktree_branch(repo_root, path)
    except (GitCommandError, OSError, subprocess.SubprocessError):
        return None
    return path if registered == f"refs/heads/{branch_name(agent)}" else None


def _clear_empty_leftover(repo_root: Path, path: Path) -> None:
    """Remove an **empty**, unregistered directory at *path*, where a checkout is about to be.

    F693: on Windows a run whose working directory is the checkout holds the folder, so a release
    made from inside it (an agent approving the task it is reviewing) has `git worktree remove
    --force` deregister the worktree and then fail to delete the directory. The empty folder then
    refused every later turn as "not the registered git worktree", a remedy only a filesystem
    action could carry out. An empty directory holds nothing anyone could salvage, so it is cleared
    here; a directory with anything in it, a link, or a registered worktree is left to the refusals
    in the callers. A removal that fails (the folder still held) leaves it to them as well.
    """
    try:
        if path.is_symlink() or not path.is_dir() or any(path.iterdir()):
            return
    except OSError:
        return
    if _registered_worktree_record(repo_root, path) is not None:
        return
    try:
        path.rmdir()
    except OSError:
        logger.warning("could not clear the empty leftover directory %s", path, exc_info=True)


def _on_another_branch(record: Dict[str, str]) -> str:
    """How a registered worktree's record says what it is on, for a sentence."""
    current = record.get("branch")
    if current:
        return current[len("refs/heads/") :] if current.startswith("refs/heads/") else current
    return f"a detached HEAD at {record.get('HEAD', '')[:12] or 'an unknown commit'}"


def _unsafe_to_switch(repo_root: Path, path: Path, record: Dict[str, str]) -> Optional[str]:
    """Why moving the checkout at *path* off the branch *record* names could lose something, or
    `None` when it could not: a clean tree, no merge under way, and nothing on the branch (or at
    the detached commit) that the main checkout's HEAD does not already have."""
    if _is_mid_merge(path):
        return "a merge is unfinished in it"
    if _has_uncommitted_changes(path):
        return "it has uncommitted changes"
    current = record.get("branch")
    if current:
        ahead = _commits_not_on_head(repo_root, current)
        if ahead:
            return (
                f"{len(ahead)} commit(s) on {_on_another_branch(record)} are not in the main branch"
            )
        return None
    tip = record.get("HEAD", "")
    if tip and (
        _run_git(repo_root, "merge-base", "--is-ancestor", tip, "HEAD", check=False).returncode == 0
    ):
        return None
    return "its detached commit is not in the main branch"


def _switch_back_or_refuse(
    repo_root: Path, path: Path, branch: str, record: Dict[str, str]
) -> None:
    """Put the registered worktree at *path* back on *branch* when that loses nothing; otherwise
    refuse by naming both branches (`wrong-branch-refusal-names-the-branch`).

    The refusal used to say the directory "is not the registered git worktree", which sent the
    operator to delete a directory that only needed switching.
    """
    why = _unsafe_to_switch(repo_root, path, record)
    exists = _resolves(repo_root, f"refs/heads/{branch}")
    if why is None:
        if exists:
            switched = _run_git(path, "checkout", branch, check=False)
        else:
            # The agent's own branch is not there yet (nothing provisioned it): cut it from the
            # main checkout's HEAD, as `ensure_worktree` does for a new checkout.
            tip = _run_git(repo_root, "rev-parse", "HEAD", check=False).stdout.strip()
            switched = _run_git(path, "checkout", "-b", branch, tip, check=False)
        if switched.returncode == 0:
            return
        why = f"git said: {switched.stderr.strip()[:300]}"
    raise IsolationUnavailableError(
        f"refusing existing path {path}: it is a registered worktree, but it is on "
        f"{_on_another_branch(record)} and the workspace has to be on {branch}. The Hub did not "
        f"switch it back because {why}. Keep what is there (merge or commit it elsewhere), then "
        f"switch it back in that checkout ({_switch_command(path, branch, exists)}); do not "
        "delete the directory. The next turn uses it as it is."
    )


def _switch_command(path: Path, branch: str, exists: bool) -> str:
    """The command that puts the checkout on *branch*: with `-c` when the branch is not there yet,
    because a bare `switch` of a branch that does not exist is `fatal: invalid reference`."""
    return f"`git -C {path} switch {'' if exists else '-c '}{branch}`"


def ensure_worktree(repo_root: Path, agent: str) -> Path:
    """Provision *agent*'s isolated checkout, creating it if absent. Idempotent.

    A branch that already exists (e.g. this agent was released via
    `release_worktree` and is now being reprovisioned) is reused rather than
    recreated from HEAD, so a previously-removed agent resumes its own history
    instead of silently starting over.

    The two ways an existing path can be wrong are refused **separately** (task 4.1), for the
    reason `_merge_prerequisites` already refuses its two failures separately: this module is
    where the operator-facing sentence is written, and the repairs differ. A link is cleared by
    removing the link — and only the link, since whatever it points at is somebody's real
    directory. A directory that is not this ref's registered worktree is cleared by getting the
    *directory* out of the way. One sentence covering both would send the operator to the wrong
    one of those, which matters here more than elsewhere because the agent's input is held
    (not discarded) until they act.
    """
    path = worktree_path(repo_root, agent)
    _clear_empty_leftover(repo_root, path)
    if path.exists():
        expected_ref = f"refs/heads/{branch_name(agent)}"
        if path.is_symlink():
            raise IsolationUnavailableError(
                f"refusing existing path {path}: it is a symlink, and {agent}'s workspace has to "
                f"be the real directory git registered as the worktree for {expected_ref}. Remove "
                f"the link itself (`rm {path}`), which leaves whatever it points at untouched, "
                "and the next turn will provision the checkout."
            )
        record = _registered_worktree_record(repo_root, path)
        if record is None:
            raise IsolationUnavailableError(
                f"refusing existing path {path}: it is not the registered git worktree "
                f"for {expected_ref}. Move or delete that directory (`rm -r {path}`) once you "
                "have salvaged anything in it; the next turn runs `git worktree prune` and "
                "provisions the checkout itself."
            )
        if record.get("branch") != expected_ref:
            # The directory is registered, just on another branch (a mend left it on `mend/<id>`):
            # switched back where that loses nothing, named in the refusal where it might.
            _switch_back_or_refuse(repo_root, path, branch_name(agent), record)
        return path

    # A worktree directory can be gone (manually deleted, or removed by something
    # other than `release_worktree`) while git's own `.git/worktrees/<name>` metadata
    # still references it — prune first so `worktree add` doesn't refuse to proceed.
    _run_git(repo_root, "worktree", "prune", check=False)

    branch = branch_name(agent)
    branch_exists = (
        _run_git(repo_root, "rev-parse", "--verify", "--quiet", branch, check=False).returncode == 0
    )
    # Asked of the ref this call will actually use, after `branch_exists` has decided which that
    # is: reusing an existing agent branch needs that branch, and creating one needs `HEAD`. A
    # guard that always asked `HEAD` refused a repository whose agent branch was ready (F347's
    # review).
    #
    # Before the `mkdir` below, so a refusal leaves nothing behind — not even an empty
    # `.agentweave/worktrees/`. `test_the_refusal_creates_no_commit_and_no_branch` asserts that,
    # and caught this exact ordering when the guard first moved down here.
    _refuse_a_ref_that_names_no_commit(repo_root, branch if branch_exists else "HEAD")

    path.parent.mkdir(parents=True, exist_ok=True)
    if branch_exists:
        # A released branch with no work beyond the primary checkout can safely catch
        # up before it is reused. Preserve it unchanged when it still carries unique
        # commits: those are the removed agent's explicitly retained work.
        is_ancestor = _run_git(
            repo_root, "merge-base", "--is-ancestor", branch, "HEAD", check=False
        )
        if is_ancestor.returncode == 0:
            _run_git(repo_root, "branch", "--force", branch, "HEAD")
        _run_git(
            repo_root, "worktree", "add", str(path), branch, timeout=_WORKTREE_ADD_TIMEOUT_SECONDS
        )
    else:
        _run_git(
            repo_root,
            "worktree",
            "add",
            "-b",
            branch,
            str(path),
            "HEAD",
            timeout=_WORKTREE_ADD_TIMEOUT_SECONDS,
        )

    _symlink_shared_dependencies(repo_root, path)
    return path


def _resolves(repo_root: Path, ref: str) -> bool:
    """Whether *ref* names a commit in this repository."""
    return (
        _run_git(
            repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False
        ).returncode
        == 0
    )


def _has_a_commit(repo_root: Path) -> bool:
    """Whether the repository holds any commit at all, on any ref.

    Asked of `--all` rather than of `HEAD`, because the two are not the same question and the
    first version of this guard confused them. `git checkout --orphan` leaves `HEAD` unborn in a
    repository whose other branches carry commits — a state where `git worktree add <path>
    <branch>` still succeeds, and where "make a first commit" is advice the operator has already
    taken. This is what separates *"there is nothing here yet"* from *"the ref this turn needs
    does not resolve"*.
    """
    result = _run_git(repo_root, "rev-list", "-n", "1", "--all", check=False)
    return result.returncode == 0 and bool(result.stdout.strip())


def _refuse_a_ref_that_names_no_commit(repo_root: Path, ref: str) -> None:
    """Refuse a checkout that has nothing to be cut from, naming the repair (F347, option (a)).

    Decided by the operator 2026-09-13 (`spec-queue/DECISIONS.md`, *"F347, decided 2026-09-13
    evening"*): refuse and say what to do. **The Hub creates no commit and no orphan branch** —
    rejected explicitly, because the Hub would then own a branch sharing no history with anything
    the operator later commits, and nothing says how that work lands. Refusing also keeps
    `repo_hygiene.py`'s stance that the Hub does not write commits into the operator's repository.

    Still open, and deliberately not addressed here: the refusing pass holds the operator's own
    message behind a condition only they can clear, without saying so. The decision left that half
    to a later round.

    **The sentence names no agent and no task**, unlike the refusals above it, because both callers
    of this one are already wrapped by a prefix that names the scope — *"Could not prepare
    {agent}'s own workspace: …"* and *"Could not prepare the checkout for task {id}: …"*
    (`api/v1/agent_trigger.py:963-981`). The obstruction and its repair are identical either way,
    so naming the scope again here would only stutter.

    **Two refusals, because there are two repairs.** A repository with no commit anywhere is asked
    for a first commit. A repository that *has* commits but whose `ref` does not resolve — an
    unborn `HEAD` after `git checkout --orphan`, or a `base` branch that has been deleted — is told
    which ref failed, because making another commit on the orphan branch would not help.
    """
    if _resolves(repo_root, ref):
        return
    project = repo_root.name or str(repo_root)
    if not _has_a_commit(repo_root):
        raise IsolationUnavailableError(
            f"{project} is a git repository with no commit yet. Make a first commit in "
            f"{repo_root}, and the turn will start."
        )
    raise IsolationUnavailableError(
        f"{ref} does not name a commit in {project}, so there is nothing to cut this checkout "
        f"from. The repository has commits on other refs — check out a branch that has one (or, "
        f"for a task, set the project's integration base to a branch that exists)."
    )


def _is_mid_merge(worktree: Path) -> bool:
    """True when a merge was started in *worktree* and never finished or aborted."""
    result = _run_git(
        worktree, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", check=False, ok_codes=(0, 1)
    )
    return result.returncode == 0


def _merge_head(worktree: Path) -> Optional[str]:
    """The commit an unfinished merge in *worktree* is bringing in, or `None` when there is none."""
    result = _run_git(
        worktree, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", check=False, ok_codes=(0, 1)
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _carries_conflict_markers(path: Path) -> bool:
    """Both a `<<<<<<< ` and a `>>>>>>> ` line, as git writes them: one alone is too common in
    ordinary text to read as an unresolved conflict."""
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return False
    lines = text.splitlines()
    return any(line.startswith("<<<<<<< ") for line in lines) and any(
        line.startswith(">>>>>>> ") for line in lines
    )


def unresolved_merge_paths(worktree: Path) -> List[str]:
    """The paths an unfinished merge in *worktree* still has conflicted (F695); empty when there is
    no merge in progress, or when every conflict has been resolved.

    Two ways a path is still conflicted: its index entry is unmerged, or it was `git add`ed with
    the conflict markers still in it -- which git accepts, and which is exactly what a blind
    `add -A` + commit would make permanent.
    """
    if not _is_mid_merge(worktree):
        return []
    unmerged = _run_git(
        worktree, "diff", "--name-only", "--diff-filter=U", check=False
    ).stdout.splitlines()
    changed = _run_git(worktree, "diff", "--name-only", "HEAD", check=False).stdout.splitlines()
    marked = [p for p in changed if p not in unmerged and _carries_conflict_markers(worktree / p)]
    return sorted({p for p in [*unmerged, *marked] if p})


def _named(task_id: str, names: Optional[Mapping[str, str]]) -> str:
    """How a commit message names a task: `names` holds what the Hub layer knows of it, because this
    module reads no database. A task it does not name is named by its stored id."""
    return (names or {}).get(task_id, task_id)


def _merge_prerequisites(
    worktree: Path,
    task_id: str,
    prerequisites: Tuple[Tuple[str, str], ...],
    names: Optional[Mapping[str, str]] = None,
) -> None:
    """Bring each `(prerequisite task, commit)` not already reachable from *worktree*'s HEAD into it.

    The merge commit names the commit and the prerequisite task that produced it (`a-task-s-checks-
    and-merges-use-its-own-work-...`, FR-4), as the catch-up's does.

    Raises `IsolationUnavailableError` on the first one that cannot be brought in. The two ways
    that happens are told apart deliberately (design D1, corrected in R3): a commit that
    *conflicts* asks the operator to reconcile two pieces of work, and a commit that is *missing*
    from the repository asks them to restore a deleted ref. A single message covering both would
    send them looking for the wrong thing.
    """
    for prerequisite_id, sha in prerequisites:
        present = _run_git(
            worktree, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False
        )
        if present.returncode != 0:
            raise IsolationUnavailableError(
                f"the work {task_id} depends on cannot be brought in: commit {sha[:12]} of "
                f"{prerequisite_id} is missing from this repository. It was recorded as a prerequisite's accepted "
                "evidence, so the branch that carried it has probably been deleted."
            )

        # D1 says only commits "not already reachable" are merged, and there is deliberately no
        # reachability check here: `git merge --no-ff <ancestor>` is *measured* to be a no-op —
        # "Already up to date.", exit 0, no commit — so an explicit `merge-base --is-ancestor`
        # guard is a branch no test can fail, which this codebase treats as a defect source. The
        # ordinary case (the prerequisite was integrated into the base before this task started)
        # is therefore handled, and `test_a_prerequisite_already_reachable_from_the_base_is_not_
        # merged_twice` pins it by commit count rather than by inspecting our own control flow.
        #
        # `--no-ff` matches `task_integration`'s merge and is load-bearing: without it a task
        # branch cut from the base would *fast-forward* onto a prerequisite's tip, so two tasks
        # would share a branch tip and the merge that brought the work in would leave no record.
        merged = _run_git(
            worktree,
            "-c",
            f"user.name={COMMIT_IDENTITY[0]}",
            "-c",
            f"user.email={COMMIT_IDENTITY[1]}",
            "merge",
            "--no-ff",
            "-m",
            f"Bring in prerequisite work {sha[:12]} ({_named(prerequisite_id, names)})",
            sha,
            check=False,
        )
        if merged.returncode != 0:
            detail = (merged.stdout or merged.stderr).strip()[:2000]
            # F835: only git's own word "CONFLICT" makes it a conflict; a hook or an index lock
            # failed the same merge and "conflicts with its base" sent the operator to the wrong place.
            reason = (
                "conflicts with its base"
                if "CONFLICT" in (merged.stdout or "") + (merged.stderr or "")
                else "could not be merged into its base"
            )
            raise IsolationUnavailableError(
                f"the work {task_id} depends on {reason}: merging prerequisite "
                f"commit {sha[:12]} of {prerequisite_id} failed. {detail}"
            )


def _catch_up_prerequisites(
    worktree: Path,
    task_id: str,
    approved: Sequence[Tuple[str, str]],
    names: Optional[Mapping[str, str]] = None,
) -> None:
    """Bring into an **existing** task branch the approved prerequisites' commits it lacks (F158).

    `a-task-checkout-catches-up-with-its-approved-prerequisites` D1-D6. The creation path merges
    prerequisites once, with an unwind that is safe only because the branch is seconds old; this is
    the other path, where the branch carries the task's own work and nothing may be destroyed:

    - nothing missing -> nothing happens (one `merge-base` per approved commit, none when there are
      none);
    - uncommitted changes with something to merge -> committed first by the auto-snapshot (the
      commit a turn's end makes), then merged (F695: refusing left the author no turn to commit
      them in). No turn is running on the checkout here -- one writing turn per task checkout (D8);
    - a merge git does not finish in time -> `merge --abort`, refused, the branch tip and files as
      before;
    - a conflict -> `merge --abort`, the branch tip and files as before, and **not** refused (F695).
      Reconciling the two pieces of work is the author's job, and refusing the turn left the author
      no turn to do it in -- only the operator, in a terminal. The checkout is handed over clean and
      the turn's prompt carries the merge to do (`unmerged_prerequisites`, read by
      `resolve_turn_workspace`); approval waits until the branch contains the commit
      (`requirement_gate`). Clean rather than mid-merge: the author starts the merge itself, so a
      conflict it leaves unfinished is its own, recognisable one (`ensure_task_worktree` hands that
      back with a note; `snapshot_worktree` will not commit it).

    Every refusal names the prerequisite task, its commit, this checkout and the command that merges
    it, because the turn is refused until somebody does (D5); the trigger's task-checkout refusal
    carries it to the operator as unstaffed work rather than a silent retry.
    """
    missing = []
    for prerequisite_id, sha in approved:
        known = _run_git(
            worktree, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False
        )
        if known.returncode != 0:
            raise IsolationUnavailableError(
                f"the approved work of {prerequisite_id}, which {task_id} depends on, cannot be "
                f"brought in: commit {sha[:12]} is missing from this repository, so the branch "
                "that carried it has probably been deleted."
            )
        contained = _run_git(worktree, "merge-base", "--is-ancestor", sha, "HEAD", check=False)
        if contained.returncode != 0:
            missing.append((prerequisite_id, sha))
    if not missing:
        return

    if _has_uncommitted_changes(worktree):
        snapshot_worktree(
            worktree,
            task_id,
            message=(
                f"Auto-snapshot: {_named(task_id, names)}, "
                "before bringing in approved prerequisite work"
            ),
        )

    for prerequisite_id, sha in missing:
        command = f"git -C {worktree} merge --no-ff {sha}"
        try:
            merged = _run_git(
                worktree,
                "-c",
                f"user.name={COMMIT_IDENTITY[0]}",
                "-c",
                f"user.email={COMMIT_IDENTITY[1]}",
                "merge",
                "--no-ff",
                "-m",
                f"Bring in approved prerequisite work {sha[:12]} ({_named(prerequisite_id, names)})",
                sha,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                _run_git(worktree, "merge", "--abort", check=False)
            raise IsolationUnavailableError(
                f"merging the approved work of {prerequisite_id} (commit {sha[:12]}) into "
                f"{task_id}'s checkout at {worktree} did not finish ({type(exc).__name__}); it was "
                f"abandoned and nothing was changed. Retry it by hand with `{command}`."
            ) from exc
        if merged.returncode != 0:
            # F695: abandoned, not refused. What the author is told is derived again from the
            # checkout (`unmerged_prerequisites`), so nothing has to be carried out of here.
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                _run_git(worktree, "merge", "--abort", check=False)
            logger.info(
                "approved work of %s (commit %s) conflicts with %s's branch; left for its author",
                prerequisite_id,
                sha[:12],
                task_id,
            )


@dataclass(frozen=True)
class UnmergedPrerequisite:
    """An approved prerequisite's commit that a task's branch does not contain (F695)."""

    prerequisite_id: str
    commit_sha: str
    #: The paths `git merge-tree` says conflict; empty when the merge would now be clean.
    paths: Tuple[str, ...] = ()


def unmerged_prerequisites(
    checkout: Path, approved: Sequence[Tuple[str, str]], ref: str = "HEAD"
) -> List[UnmergedPrerequisite]:
    """The `approved` `(prerequisite, commit)` pairs whose commit *ref* lacks (F695).

    *ref* is the checkout's `HEAD` when a turn is told, and the task's branch when approval asks
    (`requirement_gate`): one implementation of the question, so the prompt and the gate cannot
    disagree. Read from the repository rather than remembered from `_catch_up_prerequisites`, so
    the answer is what is true when it is asked. A commit the repository does not have is left out:
    the catch-up refuses the turn over it with its own remedy, and approval cannot be held on work
    nobody can merge. One `merge-base` per approved commit, and a `merge-tree` only for a missing one.
    """
    from . import git_facts

    # *ref* is resolved to a commit id first; for commit ids every answer below is a fact, so it
    # is remembered (`git_facts`, D4). A *ref* that does not resolve is asked as before.
    def _tip() -> Optional[str]:
        result = _run_git(checkout, "rev-parse", "--verify", "--quiet", ref, check=False)
        return (result.stdout.strip() or None) if result.returncode == 0 else None

    tip = git_facts.resolved(checkout, ref, _tip) or ref
    where = git_facts.root_key(checkout)
    remember = git_facts.is_full_sha(tip)
    found: List[UnmergedPrerequisite] = []
    for prerequisite_id, sha in approved:

        def _known(sha: str = sha) -> int:
            return _run_git(
                checkout, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False
            ).returncode

        def _contained(sha: str = sha) -> int:
            return _run_git(
                checkout, "merge-base", "--is-ancestor", sha, tip, check=False
            ).returncode

        if remember and git_facts.is_full_sha(sha):
            known = git_facts.fact(("commit", where, sha), _known, keep=lambda code: code == 0)
            if known != 0:
                continue
            contained = git_facts.fact(
                ("ancestor", where, sha, tip), _contained, keep=lambda code: code in (0, 1)
            )
            if contained == 0:
                continue
            paths = tuple(
                git_facts.fact(
                    ("conflicts", where, tip, sha),
                    lambda sha=sha: _merge_tree_conflicts(checkout, tip, sha),
                )
            )
        else:
            if _known() != 0:
                continue
            if _contained() == 0:
                continue
            paths = tuple(_merge_tree_conflicts(checkout, tip, sha))
        found.append(UnmergedPrerequisite(prerequisite_id, sha, paths))
    return found


def prerequisite_merge_note(
    task_id: str,
    pending: Sequence[UnmergedPrerequisite],
    names: Optional[Mapping[str, str]] = None,
) -> str:
    """The sentence a turn's prompt carries for *pending* (F695): what to merge, and that it is
    this turn's work before anything else, since approval waits for it."""
    pieces = []
    for entry in pending:
        piece = (
            f"`git merge --no-ff {entry.commit_sha}` "
            f"(the approved work of {_named(entry.prerequisite_id, names)}"
        )
        if entry.paths:
            piece += ", conflicting in " + ", ".join(entry.paths[:10])
        pieces.append(piece + ")")
    return (
        f"[AgentWeave] Approved work that {_named(task_id, names)} depends on is not on this "
        "task's branch yet, "
        "because merging it conflicts with work already here; it was left for you, and this "
        "checkout is clean. Before anything else this turn, run "
        + "; then ".join(pieces)
        + " in this checkout, resolve the conflicts, and commit the merge. This task cannot be "
        "approved until that work is on its branch."
    )


def unfinished_merge_note(
    entry: UnmergedPrerequisite,
    unresolved: Sequence[str],
    names: Optional[Mapping[str, str]] = None,
) -> str:
    """The sentence for a merge of *entry* the author started and did not finish (F695)."""
    state = (
        "still conflicted in " + ", ".join(list(unresolved)[:10])
        if unresolved
        else "its conflicts look resolved, but it was never committed"
    )
    return (
        f"[AgentWeave] The merge of the approved work of {_named(entry.prerequisite_id, names)} "
        f"(`git merge --no-ff {entry.commit_sha}`) was started in this checkout and is unfinished: "
        f"{state}. It was not auto-committed. Before anything else this turn, resolve those paths, "
        "`git add` them and `git commit` to conclude the merge (or `git merge --abort` and run the "
        "merge again). This task cannot be approved until that work is on its branch."
    )


@dataclass(frozen=True)
class ResolvedWorkspace:
    """Where a turn runs, and what its prompt has to say about that checkout (F695).

    `notes` are complete sentences the prompt builder adds to the turn's notices. Provisioning is
    the only party that knows them, and returning them is what keeps them out of a global.
    """

    path: Path
    notes: Tuple[str, ...] = ()
    #: The task's own folder was left behind and this is a fresh checkout beside it (FR-11): the
    #: sentence the Hub layer appends to the task's notes (D6). Also one of `notes`.
    replaced_note: Optional[str] = None


def catch_up_agent_worktree(repo_root: Path, worktree: Path, base: str) -> Optional[str]:
    """Bring an agent's own worktree up to *base* before an untasked turn (F607). Never refuses.

    `an-agent-checkout-catches-up-with-main`. The branch is cut once by `ensure_worktree`, so a
    reconcile or a mail turn read code main had long moved past. *base* is resolved in the
    **project** checkout (in the worktree, `HEAD` would name the worktree's own commit):

    - already contained -> nothing happens;
    - no commits of its own -> fast-forward;
    - commits of its own and a clean tree -> merged in;
    - uncommitted changes, or a conflict -> left exactly as it was (the merge aborted).

    Unlike the task catch-up, nothing here refuses the turn: an agent's own checkout is not a
    deliverable, and refusing its mail over a conflict would be an outage. Returns why it was left
    behind, or None when it is up to date.
    """
    target = _run_git(
        repo_root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}", check=False
    )
    if target.returncode != 0:
        return f"{base} does not resolve in the project checkout"
    sha = target.stdout.strip()
    contained = _run_git(worktree, "merge-base", "--is-ancestor", sha, "HEAD", check=False)
    if contained.returncode == 0:
        return None
    if _has_uncommitted_changes(worktree):
        return f"it has uncommitted changes, so {base} ({sha[:12]}) was not merged into it"
    behind_only = _run_git(worktree, "merge-base", "--is-ancestor", "HEAD", sha, check=False)
    if behind_only.returncode == 0:
        moved = _run_git(worktree, "merge", "--ff-only", sha, check=False)
    else:
        moved = _run_git(
            worktree,
            "-c",
            f"user.name={COMMIT_IDENTITY[0]}",
            "-c",
            f"user.email={COMMIT_IDENTITY[1]}",
            "merge",
            "--no-ff",
            "-m",
            f"Bring {base} up to date ({sha[:12]})",
            sha,
            check=False,
        )
    if moved.returncode != 0:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            _run_git(worktree, "merge", "--abort", check=False)
        return f"merging {base} ({sha[:12]}) into it conflicts, so it was left as it was"
    return None


def head_of(checkout: Path) -> Optional[str]:
    """The commit *checkout* is at, or None when it cannot be read. Never raises."""
    try:
        result = _run_git(checkout, "rev-parse", "HEAD", check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def carry_turn_work_to_task(
    repo_root: Path,
    worktree: Path,
    start_head: str,
    task_id: str,
    base: str,
    prerequisites: Sequence[Tuple[str, str]] = (),
    approved: Sequence[Tuple[str, str]] = (),
) -> Optional[str]:
    """Cherry-pick the commits a turn made in an agent's own *worktree* onto *task_id*'s branch.

    F603 (`work-from-a-mid-turn-claim-reaches-the-task`): a turn that claimed its task mid-turn
    worked in the agent's checkout, while the review and Land read the task's branch. The range is
    the turn's own -- *start_head* (its HEAD at spawn) to HEAD now -- without merges (a catch-up
    merge from main precedes the spawn). A cherry-pick, not a merge of the agent's branch, which
    would carry the agent's other work along with it (F58).

    The task checkout is provisioned as any task turn's would be. A dirty task checkout or a
    conflicting pick leaves both branches as they were and returns why; None when carried or when
    there was nothing to carry.
    """
    end = head_of(worktree)
    if end is None or end == start_head:
        return None
    listed = _run_git(
        worktree, "rev-list", "--reverse", "--no-merges", f"{start_head}..{end}", check=False
    )
    commits = listed.stdout.split() if listed.returncode == 0 else []
    if not commits:
        return None
    task_checkout = ensure_task_worktree(repo_root, task_id, base, prerequisites, approved)
    if _has_uncommitted_changes(task_checkout):
        return (
            f"{task_id}'s checkout at {task_checkout} has uncommitted changes, so the "
            f"{len(commits)} commit(s) this turn made in {worktree} were not carried onto it"
        )
    before = head_of(task_checkout)
    for sha in commits:
        if (
            _run_git(
                task_checkout, "merge-base", "--is-ancestor", sha, "HEAD", check=False
            ).returncode
            == 0
        ):
            continue
        picked = _run_git(
            task_checkout,
            "-c",
            f"user.name={COMMIT_IDENTITY[0]}",
            "-c",
            f"user.email={COMMIT_IDENTITY[1]}",
            "cherry-pick",
            "--keep-redundant-commits",
            sha,
            check=False,
        )
        if picked.returncode != 0:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                _run_git(task_checkout, "cherry-pick", "--abort", check=False)
            if before:
                _run_git(task_checkout, "reset", "--hard", before, check=False)
            return (
                f"commit {sha[:12]} of this turn conflicts with {task_id}'s branch, so its work "
                f"stayed in {worktree}; nothing was changed on the task's branch"
            )
    return None


def _unwind_task_worktree(repo_root: Path, path: Path, branch: str) -> None:
    """Undo a half-provisioned task checkout, in the order git forces (design D1).

    A branch that is checked out in a worktree cannot be deleted, so the removal has to come
    first; and `worktree prune` last, matching `ensure_worktree`'s own defence against metadata
    outliving a directory.

    Every step is `check=False` on purpose: a cleanup step that fails must not replace the
    refusal the operator needs to read with a second, less useful one.

    Deliberately **not** `release_task_worktree`, which snapshots the dirty tree onto the branch
    before removing the checkout — here that would commit a conflicted merge as though it were
    the agent's work, and then keep the branch carrying it.

    `branch -D` is safe unconditionally only because this function is reached solely from the
    creation path, seconds after `worktree add -b` made the branch: it carries nothing that was
    not already reachable from the base.
    """
    if path.is_dir():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            _run_git(path, "merge", "--abort", check=False)
    try:
        remove_worktree(repo_root, path, check=False)
    except LinkRemovalError:
        logger.warning("left %s in place: a link inside it could not be removed", path)
    _run_git(repo_root, "branch", "-D", branch, check=False)
    _run_git(repo_root, "worktree", "prune", check=False)


@dataclass(frozen=True)
class TaskCheckout:
    """A task's provisioned checkout, and the sentence its task carries when it was replaced.

    `replaced_note` is set only when the task's own folder was left behind with tracked files
    differing from its branch and a fresh checkout was made beside it (FR-11): the Hub layer appends
    it to the task's notes (D6), since this module does not read or write the database.
    """

    path: Path
    replaced_note: Optional[str] = None


def ensure_task_worktree(
    repo_root: Path,
    task_id: str,
    base: str,
    prerequisites: Sequence[Tuple[str, str]] = (),
    approved: Sequence[Tuple[str, str]] = (),
    names: Optional[Mapping[str, str]] = None,
) -> Path:
    """Provision *task_id*'s isolated checkout at *base*, creating it if absent. Idempotent.

    The path of `provision_task_checkout`. A replacement's sentence (FR-11) is kept for
    `resolve_turn_workspace`, which made this call and collects it at once, keyed by the path.
    """
    checkout = provision_task_checkout(repo_root, task_id, base, prerequisites, approved, names)
    if checkout.replaced_note is not None:
        _replaced_notes[str(checkout.path)] = checkout.replaced_note
    return checkout.path


#: `ensure_task_worktree`'s replacement sentences, by checkout path, until its caller collects them.
_replaced_notes: Dict[str, str] = {}


def provision_task_checkout(
    repo_root: Path,
    task_id: str,
    base: str,
    prerequisites: Sequence[Tuple[str, str]] = (),
    approved: Sequence[Tuple[str, str]] = (),
    names: Optional[Mapping[str, str]] = None,
) -> TaskCheckout:
    """Provision *task_id*'s isolated checkout at *base*, creating it if absent. Idempotent.

    The per-task counterpart of `ensure_worktree` (design D1). `base` and `prerequisites` are
    parameters rather than anything this module looks up: it is independent of the DB/session
    layer by design (see the module docstring), so the Hub layer resolves the project's
    integration base and `task_integration.integration_targets` and passes plain values in.

    `prerequisites` are merged when the branch is created, with the all-or-nothing unwind below —
    safe precisely because the branch is seconds old and carries nothing unique. On any later call
    the branch carries the task's own work, so only `approved` — `(prerequisite task, commit)` pairs
    of prerequisites at `approved` — are brought in, never destructively
    (`_catch_up_prerequisites`, F158): a prerequisite approved after the branch was cut reaches it.

    Provisioning is all-or-nothing: a prerequisite that cannot be brought in leaves no checkout
    and no branch behind, and refuses the turn.

    **A half-removed checkout never refuses** (FR-10, FR-11): a folder at the task's path that git
    no longer treats as its checkout (no `.git` link, or not registered) is registered again in
    place when its tracked files match the branch tip, and otherwise left untouched while a fresh
    checkout is made beside it (`_recover_half_removed`).
    """
    path = task_worktree_path(repo_root, task_id)
    branch = task_branch_name(task_id)
    expected_ref = f"refs/heads/{branch}"

    replacement = _replacement_checkout(repo_root, task_id)
    if replacement is not None and (replacement / ".git").exists():
        # A fresh checkout made when this path was left behind (FR-11): later turns run there.
        return TaskCheckout(_hand_over_registered(replacement, task_id, approved, names))

    _clear_empty_leftover(repo_root, path)
    if path.exists():
        # Split for the same reason as `ensure_worktree`'s, and the branches below are what the
        # requirement's "a different obstruction at the same path states a different remedy" is
        # about: at this one path, a link is removed, a half-removed checkout is recovered, and a
        # mid-merge checkout must **not** be — it is the right directory in a bad state.
        if path.is_symlink():
            raise IsolationUnavailableError(
                f"refusing existing path {path}: it is a symlink, and the checkout for {task_id} "
                f"has to be the real directory git registered as the worktree for {expected_ref}. "
                f"Remove the link itself (`rm {path}`), which leaves whatever it points at "
                "untouched, and the next turn will provision the checkout."
            )
        record = _registered_worktree_record(repo_root, path)
        if record is None or not os.path.lexists(path / ".git"):
            # Not registered, or registered with its `.git` link gone -- where every git command
            # run inside it would walk up to the project checkout and answer about that instead.
            return _recover_half_removed(
                repo_root, path, task_id, base, prerequisites, approved, names
            )
        if record.get("branch") != expected_ref:
            # Registered, on another branch: a task's checkout holds the task's work, so it is
            # never switched on the Hub's own initiative -- but the refusal says what it is on.
            raise IsolationUnavailableError(
                f"refusing existing path {path}: it is a registered worktree, but it is on "
                f"{_on_another_branch(record)} and the checkout for {task_id} has to be on "
                f"{branch}. Switch it back in that checkout "
                f"({_switch_command(path, branch, _resolves(repo_root, f'refs/heads/{branch}'))}) "
                "once nothing on the other branch is lost; do not delete the directory."
            )
        return TaskCheckout(_hand_over_registered(path, task_id, approved, names))

    return TaskCheckout(
        _provision_at(repo_root, path, task_id, base, prerequisites, approved, names)
    )


def _hand_over_registered(
    path: Path,
    task_id: str,
    approved: Sequence[Tuple[str, str]],
    names: Optional[Mapping[str, str]],
) -> Path:
    """Hand over *task_id*'s registered checkout at *path*, caught up with approved prerequisites."""
    if _is_mid_merge(path) and _merge_head(path) in {sha for _, sha in approved}:
        # F695: the author's own unfinished merge of an approved prerequisite -- the merge its
        # prompt told it to run. Handed back as it is, and `resolve_turn_workspace` tells the
        # turn which paths are still conflicted. Nothing else is merged into a mid-merge tree.
        return path
    if _is_mid_merge(path):
        # The one state a process killed between `worktree add` and the unwind can leave.
        # `ensure_worktree`'s idempotent path returns any correctly-registered directory
        # unexamined; handing this one over asks the agent to work out what happened to it
        # from a tree full of conflict markers.
        raise IsolationUnavailableError(
            f"refusing the checkout for {task_id} at {path}: it was left in an unfinished "
            f"merge. Finish it or abandon it in that checkout (`git -C {path} merge --abort`) "
            "before this task runs again. Do not remove the directory: it is the registered "
            "checkout for this task and carries its work."
        )
    _catch_up_prerequisites(path, task_id, approved, names)
    return path


def _branch_exists(repo_root: Path, branch: str) -> bool:
    return (
        _run_git(repo_root, "rev-parse", "--verify", "--quiet", branch, check=False).returncode == 0
    )


def _provision_at(
    repo_root: Path,
    path: Path,
    task_id: str,
    base: str,
    prerequisites: Sequence[Tuple[str, str]],
    approved: Sequence[Tuple[str, str]],
    names: Optional[Mapping[str, str]],
) -> Path:
    """Add a checkout of *task_id*'s branch at *path*, which nothing occupies, cutting the branch
    from *base* when it does not exist yet."""
    branch = task_branch_name(task_id)
    _run_git(repo_root, "worktree", "prune", check=False)

    branch_exists = _branch_exists(repo_root, branch)
    # The same refusal as `ensure_worktree`'s, and it belongs on this path too: a task turn hit
    # the identical `fatal: invalid reference` (measured 2026-09-22; F347 recorded only the agent
    # path). Asked of the ref this call uses — the task's own branch when it is being resumed,
    # and `base` when it is being cut — because `base` is a parameter and can name a branch that
    # was deleted, which is not the same failure as an empty repository.
    _refuse_a_ref_that_names_no_commit(repo_root, branch if branch_exists else base)

    path.parent.mkdir(parents=True, exist_ok=True)
    if branch_exists:
        # The task was released (design D5) and is being worked again. Its own history is on
        # the branch, so it resumes from there rather than restarting at the base; prerequisites
        # approved since the branch was cut are brought in (F158).
        _run_git(
            repo_root, "worktree", "add", str(path), branch, timeout=_WORKTREE_ADD_TIMEOUT_SECONDS
        )
        _symlink_shared_dependencies(repo_root, path)
        _catch_up_prerequisites(path, task_id, approved, names)
        return path

    _run_git(
        repo_root,
        "worktree",
        "add",
        "-b",
        branch,
        str(path),
        base,
        timeout=_WORKTREE_ADD_TIMEOUT_SECONDS,
    )
    try:
        _merge_prerequisites(path, task_id, tuple(prerequisites), names)
    except IsolationUnavailableError:
        _unwind_task_worktree(repo_root, path, branch)
        raise

    _symlink_shared_dependencies(repo_root, path)
    return path


def _recover_half_removed(
    repo_root: Path,
    path: Path,
    task_id: str,
    base: str,
    prerequisites: Sequence[Tuple[str, str]],
    approved: Sequence[Tuple[str, str]],
    names: Optional[Mapping[str, str]],
) -> TaskCheckout:
    """Recover *task_id*'s folder at *path* that git no longer treats as its checkout (D2).

    Its tracked files are compared with the tip of the task's branch (`_tracked_files_differing`).
    They match: the folder is registered again in place (FR-10) -- nothing is deleted or moved,
    which a folder another process holds open on Windows would not allow anyway. They differ: the
    folder is left exactly as it is, uncommitted work and all, and a fresh checkout of the branch
    is made at the lowest free `<path>-<n>` (FR-11); the returned note says so for the task.

    With no branch to compare against (deleted by hand) nothing can be registered as the task's
    checkout, so the folder is compared with *base*, which a new branch is cut from, and replaced.
    """
    branch = task_branch_name(task_id)
    # A registration whose `.git` link is gone is pruned first: it holds the branch, and leaving
    # it would have git refuse both the registration in place and the fresh checkout.
    _run_git(repo_root, "worktree", "prune", check=False)
    branch_exists = _branch_exists(repo_root, branch)
    compared_with = branch if branch_exists else base
    _refuse_a_ref_that_names_no_commit(repo_root, compared_with)
    differing = _tracked_files_differing(repo_root, path, compared_with)

    # A `.git` directory is a repository of its own, not a checkout's link: never replaced.
    own_repository = (path / ".git").is_dir() and not (path / ".git").is_symlink()
    if branch_exists and differing == 0 and not own_repository:
        _reregister_in_place(repo_root, path, branch)
        _symlink_shared_dependencies(repo_root, path)
        _catch_up_prerequisites(path, task_id, approved, names)
        logger.info("registered the half-removed checkout %s on %s again", path, branch)
        return TaskCheckout(path)

    fresh = _free_replacement_path(path)
    _provision_at(repo_root, fresh, task_id, base, prerequisites, approved, names)
    note = _replaced_note(path, differing, compared_with, fresh)
    logger.warning("%s", note)
    return TaskCheckout(fresh, replaced_note=note)


def _replaced_note(old: Path, differing: int, compared_with: str, fresh: Path) -> str:
    """The sentence the task shows for a replaced checkout (FR-11, the Contract)."""
    return (
        f"Checkout {old} was left behind: {differing} tracked file(s) differ from "
        f"{compared_with}. A fresh checkout is at {fresh}; the old folder was not changed."
    )


def replacement_note(repo_root: Path, task_id: str, checkout: Path) -> Optional[str]:
    """The replaced-checkout sentence for *task_id*, derived again from what is on disk, when
    *checkout* is a replacement beside its own folder and that folder is still there (FR-11).

    For a turn whose task's notes do not carry the sentence yet: the turn that made the
    replacement may have been rolled back before the note was written. The count is of the old
    folder against the branch as it is now. None when there is nothing to say.
    """
    own = task_worktree_path(repo_root, task_id)
    if (
        checkout.absolute() == own.absolute()
        or not own.is_dir()
        or own.is_symlink()
        or _replacement_checkout(repo_root, task_id) is None
    ):
        return None
    branch = task_branch_name(task_id)
    try:
        differing = _tracked_files_differing(repo_root, own, branch)
    except (GitCommandError, OSError, subprocess.SubprocessError, tarfile.TarError):
        logger.warning("could not compare %s with %s again", own, branch, exc_info=True)
        return None
    return _replaced_note(own, differing, branch, checkout)


def _free_replacement_path(path: Path) -> Path:
    """The lowest `<path>-<n>`, from 2, that nothing occupies (D2)."""
    n = 2
    while os.path.lexists(path.with_name(f"{path.name}-{n}")):
        n += 1
    return path.with_name(f"{path.name}-{n}")


def _reregister_in_place(repo_root: Path, path: Path, branch: str) -> None:
    """Make the existing folder *path* the registered checkout of *branch*, writing nothing in it
    but its `.git` link (FR-10).

    `git worktree add` refuses a non-empty directory, so the registration is made at an empty
    sibling with `--no-checkout` (no files written), its `.git` link moved into *path*, and
    `git worktree repair` pointed at the new place. The index is then read from the branch tip
    (`reset` without `--hard` writes no working file), so git sees the files already there as the
    checkout's own.
    """
    n = 1
    while os.path.lexists(path.with_name(f"{path.name}.relink-{n}")):
        n += 1
    staging = path.with_name(f"{path.name}.relink-{n}")
    _run_git(
        repo_root,
        "worktree",
        "add",
        "--no-checkout",
        str(staging),
        branch,
        timeout=_WORKTREE_ADD_TIMEOUT_SECONDS,
    )
    try:
        link = (staging / ".git").read_text(encoding="utf-8")
        # Removed first, not overwritten: Git for Windows hides the link (`core.hideDotFiles`),
        # and Windows refuses to truncate a hidden file.
        if os.path.lexists(path / ".git"):
            (path / ".git").unlink()
        (path / ".git").write_text(link, encoding="utf-8")
        (staging / ".git").unlink()
    finally:
        with contextlib.suppress(OSError):
            staging.rmdir()
    _run_git(repo_root, "worktree", "repair", str(path))
    _run_git(path, "reset", "--quiet")
    _run_git(path, "update-index", "-q", "--refresh", check=False)


def _tracked_files_differing(repo_root: Path, folder: Path, ref: str) -> int:
    """How many files *ref* tracks that *folder* does not hold as a checkout of it would (D2).

    "As a checkout would" includes line endings: `git archive` applies the attributes and
    `core.autocrlf` conversion a checkout applies on this machine, so its bytes are what is
    compared, streamed rather than held. A tracked file that is missing, or a directory where it
    should be, differs. Untracked and ignored files (build output, linked dependency folders) are
    not looked at, nor are submodules. A file the archive leaves out (`export-ignore`) is compared
    through git's clean filter instead.
    """
    listing = _run_git(repo_root, "ls-tree", "-r", "-z", "--full-tree", ref)
    tracked: Dict[str, str] = {}
    for item in listing.stdout.split("\0"):
        meta, tab, name = item.partition("\t")
        parts = meta.split()
        if tab and len(parts) == 3 and parts[1] == "blob":
            tracked[name] = parts[2]
    differing = 0
    seen = set()
    args = ["git", "-c", "core.quotepath=off", "archive", "--format=tar", ref]
    with traces.command(args):
        process = subprocess.Popen(  # noqa: S603 -- a fixed git argv
            args,
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            **no_console_kwargs(),
        )
        try:
            assert process.stdout is not None
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                for member in archive:
                    if member.name not in tracked:
                        continue
                    seen.add(member.name)
                    on_disk = folder / member.name
                    if member.issym():
                        same = on_disk.is_symlink() and os.readlink(on_disk) == member.linkname
                    elif member.isfile():
                        source = archive.extractfile(member)
                        same = source is not None and _same_bytes(on_disk, member.size, source)
                    else:
                        same = False
                    differing += 0 if same else 1
        finally:
            if process.stdout is not None:
                process.stdout.close()
            process.wait(timeout=_GIT_TIMEOUT_SECONDS)
    for name, sha in tracked.items():
        if name in seen:
            continue
        on_disk = folder / name
        if on_disk.is_symlink() or not on_disk.is_file():
            differing += 1
            continue
        hashed = _run_git(repo_root, "hash-object", f"--path={name}", str(on_disk), check=False)
        differing += 0 if hashed.stdout.strip() == sha else 1
    return differing


def _same_bytes(path: Path, size: int, source: Any) -> bool:
    """Whether the regular file at *path* holds exactly the *size* bytes *source* yields."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
            return False
        with path.open("rb") as handle:
            while True:
                expected = source.read(1 << 16)
                if not expected:
                    return bool(handle.read(1) == b"")
                if handle.read(len(expected)) != expected:
                    return False
    except OSError:
        return False


def resolve_review_commit(repo_root: Path, sha: str) -> str:
    """Return the full SHA *sha* names, or refuse with a reason (tasks 1.5, 2.2).

    `^{commit}` rather than a bare verify: a tag or a tree would otherwise pass here and fail later
    inside `worktree add`, where the error names git's plumbing instead of the review.
    """
    if not sha or not sha.strip():
        raise ReviewCommitUnavailableError("no commit was given to review")
    candidate = sha.strip()
    result = _run_git(
        repo_root, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}", check=False
    )
    resolved = result.stdout.strip()
    if result.returncode != 0 or not resolved:
        raise ReviewCommitUnavailableError(
            f"commit {candidate} is not present in this repository, so there is nothing to check "
            "out for review"
        )
    return resolved


def existing_review_checkout(repo_root: Path, agent: str) -> Optional[Path]:
    """*agent*'s review checkout if git really tracks a detached one there, else `None`.

    Provisions nothing, for the same reason `existing_worktree` provisions nothing, and tests the
    registration rather than the directory for the same reason too: a git command run with `cwd`
    set to an untracked directory answers about the *enclosing* repository, so an abandoned
    directory would look like a passing case.

    A record carrying a `branch` is rejected. That path is supposed to be detached (design D2); if
    something has put a branch there it is not ours to reuse silently.
    """
    try:
        path = review_path(repo_root, agent)
    except ValueError:
        return None
    return _existing_detached(repo_root, path)


def _existing_detached(repo_root: Path, path: Path) -> Optional[Path]:
    """*path* if git really tracks a detached worktree there, else `None`."""
    if not path.is_dir() or path.is_symlink():
        return None
    try:
        record = _registered_worktree_record(repo_root, path)
    except (GitCommandError, OSError, subprocess.SubprocessError):
        return None
    if record is None or record.get("branch"):
        return None
    return path


def _index_lock(checkout: Path) -> Optional[Path]:
    """The `index.lock` path in *checkout*'s own git dir (`.git/worktrees/<name>`), or `None`.

    `None` for anything but a linked worktree: the operator's main checkout (`.git` a directory,
    its git dir the repository's own) is never the Hub's to clear a lock in.
    """
    if not (checkout / ".git").is_file():
        return None
    try:
        git_dir = _run_git(checkout, "rev-parse", "--absolute-git-dir").stdout.strip()
    except (GitCommandError, OSError, subprocess.SubprocessError):
        return None
    if not git_dir or Path(git_dir).parent.name != "worktrees":
        return None
    return Path(git_dir) / "index.lock"


def _clear_if_stale(lock: Path) -> bool:
    """Remove *lock* if it is stale; return whether it is gone (F1197).

    The rule: at least `STALE_INDEX_LOCK_SECONDS` old, and deleting it succeeds -- on Windows a
    lock a live git still holds open cannot be deleted, which refuses the one case the age cannot
    see. Only a linked worktree's lock is ever passed here (`_index_lock`), never the operator's
    main checkout's: a review checkout's, or an agent's or task's while no run of it is live
    (`clear_stale_index_lock`).
    """
    try:
        age = time.time() - lock.stat().st_mtime
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if age < STALE_INDEX_LOCK_SECONDS:
        return False
    try:
        lock.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    logger.warning("removed a stale %s (%.0fs old)", lock, age)
    return True


def clear_stale_index_lock(checkout: Path) -> None:
    """Clear a stale `index.lock` in an agent's or task's checkout before the Hub's git there
    (F1197, AW-152); refuse naming the file when one stays.

    The caller asks only while **no run of that agent or task is live**: agents run their own git
    in these checkouts, so until their turns are over a lock may be a live git's and is not the
    Hub's to judge. With none live, and the Hub's own worktree work serialized, a lock left is a
    killed git's -- which blocks the Hub's snapshot and catch-up, and then the next turn's own
    first commit. One `_clear_if_stale` will not remove (younger than the threshold, or held open)
    is refused as `CheckoutLockedError`, so it is named rather than failing every later step.
    """
    if not checkout.is_dir():
        return
    lock = _index_lock(checkout)
    if lock is None or _clear_if_stale(lock):
        return
    raise CheckoutLockedError(
        lock,
        f"{lock} blocks the Hub's git in {checkout}, and no run of it is live. The Hub removes that "
        f"lock itself once it is {STALE_INDEX_LOCK_SECONDS}s old and no process holds it open; if "
        "no git is running in that checkout, delete the file.",
    )


def _repoint_review_checkout(path: Path, commit: str) -> None:
    """`checkout --force --detach` at *commit*, past a stale `index.lock` (F1197).

    A stale lock is cleared before the checkout; a checkout that still fails on the lock clears it
    again and is retried once. A lock that stays is refused as `ReviewCheckoutLockedError`, which
    names the file.
    """
    lock = _index_lock(path)
    if lock is not None:
        _clear_if_stale(lock)
    try:
        _run_git(path, "checkout", "--force", "--detach", commit)
        return
    except GitCommandError as exc:
        if lock is None or "index.lock" not in (exc.stderr or ""):
            raise
        failure = exc
    if _clear_if_stale(lock):
        try:
            _run_git(path, "checkout", "--force", "--detach", commit)
            return
        except GitCommandError as exc:
            if "index.lock" not in (exc.stderr or ""):
                raise
            failure = exc
    raise ReviewCheckoutLockedError(
        lock,
        f"{lock} blocks re-pointing the review checkout at {path}. The Hub removes that lock "
        f"itself once it is {STALE_INDEX_LOCK_SECONDS}s old and no process holds it open; if no "
        f"git is running in that checkout, delete the file. ({failure.stderr.strip()})",
    )


def ensure_review_checkout(
    repo_root: Path, agent: str, sha: str, *, run_id: Optional[str] = None
) -> Path:
    """Provision *agent*'s review checkout, detached at *sha*. Idempotent (task 1.2).

    Created on the first review and **re-pointed** on every one after it, so the number of these
    directories is bounded by the roster rather than by the number of reviews (design D3).

    *Detached, with no branch* (design D2). A branch invites a commit, and a reviewer is not an
    author — if it wants a change made, the product already has `revision_needed` and the author
    makes it. Detached also means git itself states the role: `git status` in here says
    "HEAD detached at <sha>", so the environment tells the agent what it is doing rather than
    depending on the prompt to. An accidental commit is then orphaned and harmless.

    `checkout --force`, because a review checkout is disposable and the reviewer is not its author:
    a tracked file it modified must not be able to block the next review. Untracked files are left
    alone — `--force` does not remove them — so a scratch note costs nothing.

    *run_id* (FR-8): the review run's own checkout, `review_run_path`, for a project whose parallel
    switch is on, where two reviews by one agent may run at once. Released when the run ends
    (`release_review_run_checkout`), so the set stays bounded by the runs in flight.
    """
    commit = resolve_review_commit(repo_root, sha)
    path = review_run_path(repo_root, agent, run_id) if run_id else review_path(repo_root, agent)

    _clear_empty_leftover(repo_root, path)
    if path.exists():
        if _existing_detached(repo_root, path) is None:
            raise IsolationUnavailableError(
                f"refusing existing path {path}: it is not a detached git worktree registered for "
                f"{agent}'s reviews"
            )
        _repoint_review_checkout(path, commit)
    else:
        # Same reason as `ensure_worktree`: git's own `.git/worktrees/<name>` metadata can outlive
        # a directory removed by something other than `release_review_checkout`, and `worktree add`
        # refuses to proceed while it does.
        _run_git(repo_root, "worktree", "prune", check=False)
        path.parent.mkdir(parents=True, exist_ok=True)
        _run_git(
            repo_root,
            "worktree",
            "add",
            "--detach",
            str(path),
            commit,
            timeout=_WORKTREE_ADD_TIMEOUT_SECONDS,
        )

    # Task 1.3, and design D6: without this the reviewer cannot run the suite, which is the entire
    # justification for giving it a checkout rather than a diff.
    _symlink_shared_dependencies(repo_root, path)
    return path


def release_review_run_checkout(repo_root: Path, path: Path) -> bool:
    """Remove one review run's own checkout (`review_run_path`) once its run has ended. Returns
    whether one was removed. Anything else at *path* is left alone: only a detached worktree under
    `.agentweave/reviews/` named `<agent>.<run>` is ever this function's to remove."""
    if not is_review_run_checkout(repo_root, path) or _existing_detached(repo_root, path) is None:
        return False
    remove_worktree(repo_root, path, check=False, fallback=True)
    _run_git(repo_root, "worktree", "prune", check=False)
    return True


def release_review_checkout(repo_root: Path, agent: str, *, run_id: Optional[str] = None) -> bool:
    """Remove *agent*'s review checkout. Returns whether there was one (task 1.4).

    Nothing is preserved and nothing needs to be. A working worktree is released carefully because
    it carries the agent's own unmerged work; a review checkout carries no work by construction —
    it is detached, and anything committed onto it was already orphaned.
    """
    try:
        path = (
            review_run_path(repo_root, agent, run_id) if run_id else review_path(repo_root, agent)
        )
    except ValueError:
        return False
    if not path.exists():
        return False
    remove_worktree(repo_root, path, check=False, fallback=True)
    _run_git(repo_root, "worktree", "prune", check=False)
    return True


def existing_thread_worktree(repo_root: Path, agent: str, thread: str) -> Optional[Path]:
    """*thread*'s worktree if git really tracks one there on its own branch, else `None`.
    Provisions nothing, for `existing_worktree`'s reasons."""
    try:
        path = thread_worktree_path(repo_root, agent, thread)
        expected = f"refs/heads/{thread_branch_name(agent, thread)}"
    except ValueError:
        return None
    if not path.is_dir() or path.is_symlink():
        return None
    try:
        registered = _registered_worktree_branch(repo_root, path)
    except (GitCommandError, OSError, subprocess.SubprocessError):
        return None
    return path if registered == expected else None


def ensure_thread_worktree(repo_root: Path, agent: str, thread: str, base: str) -> Path:
    """Provision the worktree of a chat with one of its own (FR-13, D6). Idempotent.

    Created on the thread's first writing turn on `thread/<agent>/<thread>`, cut from *base* (the
    project's main branch, resolved in the project checkout), and reused by every later turn. A
    branch that already exists (its worktree removed, or lost) is checked out as it is, never reset:
    it carries the thread's work. An existing path that is anything but this branch's registered
    worktree is refused, naming it, rather than switched: a thread's folder is not shared with any
    other branch, so whatever is there is somebody's.
    """
    path = thread_worktree_path(repo_root, agent, thread)
    branch = thread_branch_name(agent, thread)
    _clear_empty_leftover(repo_root, path)
    if path.exists():
        if existing_thread_worktree(repo_root, agent, thread) is None:
            raise IsolationUnavailableError(
                f"refusing existing path {path}: it is not the registered git worktree for "
                f"refs/heads/{branch}. Move or delete that directory once you have salvaged "
                "anything in it; the next turn provisions the thread's checkout itself."
            )
        return path
    _run_git(repo_root, "worktree", "prune", check=False)
    exists = _resolves(repo_root, f"refs/heads/{branch}")
    _refuse_a_ref_that_names_no_commit(repo_root, branch if exists else base)
    path.parent.mkdir(parents=True, exist_ok=True)
    if exists:
        _run_git(
            repo_root, "worktree", "add", str(path), branch, timeout=_WORKTREE_ADD_TIMEOUT_SECONDS
        )
    else:
        _run_git(
            repo_root,
            "worktree",
            "add",
            "-b",
            branch,
            str(path),
            f"{base}^{{commit}}",
            timeout=_WORKTREE_ADD_TIMEOUT_SECONDS,
        )
    _symlink_shared_dependencies(repo_root, path)
    return path


@dataclass
class ThreadRelease:
    """What `release_thread_worktree` did: whether the worktree went, and why not when it stayed."""

    removed: bool
    branch: str
    kept_reason: Optional[str] = None


def release_thread_worktree(
    repo_root: Path, agent: str, thread: str, main_branch: Optional[str]
) -> ThreadRelease:
    """Remove an archived thread's worktree when nothing in it is unmerged (FR-14).

    The worktree goes only when its tree is clean, no merge is under way in it, and its branch has
    no commit that is not on *main_branch*. The branch itself always stays (D6: removing a worktree
    never removes its branch), so nothing here can delete work. Anything unmerged keeps the
    worktree, with the reason. With no resolvable main branch nothing can be called merged, so
    nothing is removed.
    """
    branch = thread_branch_name(agent, thread)
    path = thread_worktree_path(repo_root, agent, thread)
    if not main_branch or not _resolves(repo_root, main_branch):
        return ThreadRelease(False, branch, "the project has no main branch to compare with")
    checkout = existing_thread_worktree(repo_root, agent, thread)
    if checkout is not None:
        if _is_mid_merge(checkout):
            return ThreadRelease(False, branch, "a merge is unfinished in it")
        if _has_uncommitted_changes(checkout):
            return ThreadRelease(False, branch, "it has uncommitted changes")
    if _resolves(repo_root, f"refs/heads/{branch}"):
        ahead = _run_git(repo_root, "rev-list", f"{main_branch}..{branch}", check=False)
        if ahead.returncode != 0:
            return ThreadRelease(
                False, branch, f"{branch} could not be compared with {main_branch}"
            )
        unmerged = [line for line in ahead.stdout.splitlines() if line.strip()]
        if unmerged:
            return ThreadRelease(
                False, branch, f"{len(unmerged)} commit(s) on {branch} are not on {main_branch}"
            )
    if checkout is None:
        if path.exists():
            # A directory that is not the registered worktree is not ours to delete.
            return ThreadRelease(False, branch, f"{path} is not the thread's registered worktree")
        return ThreadRelease(False, branch)
    remove_worktree(repo_root, checkout, check=False, fallback=True)
    _run_git(repo_root, "worktree", "prune", check=False)
    return ThreadRelease(True, branch)


def resolve_agent_workspace(repo_root: Path, agent: str, config: Dict[str, Any]) -> Path:
    """Return the directory a spawned *agent* process should use as its cwd.

    Writing agents get an isolated worktree, provisioned here if needed. Read-only
    agents share *repo_root*.

    **Absence of a repository is a degradation; failing to provision one is an error**
    (design.md Decision 1). The two look alike and are not. Where *repo_root* is not a
    git repository there is no isolation on offer — no branch exists, no primary checkout
    is at risk, and running in place is the only thing the Hub could do, so it does that.
    Where the project *is* a repository and `ensure_worktree` fails, it still raises:
    falling back there would put a writing agent on the operator's primary checkout,
    mutating the working copy their editor and CI read, which is the silent lost update
    this module exists to prevent.

    Seeding the Hub's ignore rules here rather than only at registration is deliberate: a
    project registered before a pattern existed never passes through `open_existing` again,
    and this is the one funnel every triggered agent goes through. It runs before the
    worktree is provisioned so the rules are in place before there is anything to ignore.
    """
    seed_repo_excludes(repo_root)
    if not is_writing_agent(config):
        return repo_root
    if not is_git_repo(repo_root):
        # Nothing to isolate from. `is_git_repo` also answers False for a machine with no
        # `git` at all, which is correct here for the same reason: that machine has no
        # isolation to offer either, and refusing every turn on it was a total outage.
        return repo_root
    return ensure_worktree(repo_root, agent)


def takes_task_workspace(repo_root: Path, config: Dict[str, Any], task_id: Optional[str]) -> bool:
    """Whether this turn's workspace is *the task's own checkout* rather than a shared one.

    Split out of `resolve_turn_workspace` for design D8. The one-turn-per-task refusal applies to
    exactly the turns that get a task checkout and to no others, and stating that twice is how the
    refusal and the resolution drift apart — an over-broad copy would forbid a read-only agent or a
    grandfathered task, each of which is safe today and is named in D8 as an exemption. So the
    refusal asks this function, `resolve_turn_workspace` obeys it, and a change to either moves
    both.
    """
    return task_id is not None and is_writing_agent(config) and is_git_repo(repo_root)


def resolve_turn_workspace(
    repo_root: Path,
    agent: str,
    config: Dict[str, Any],
    *,
    task_id: Optional[str] = None,
    base: Optional[str] = None,
    prerequisites: Sequence[Tuple[str, str]] = (),
    approved: Sequence[Tuple[str, str]] = (),
    catch_up_to: Optional[str] = None,
    names: Optional[Mapping[str, str]] = None,
    clear_stale_lock: bool = False,
    thread: Optional[str] = None,
) -> ResolvedWorkspace:
    """Return the directory a spawned process should use as its cwd, for *this turn* (design D3),
    with the notes its prompt carries about that checkout (`ResolvedWorkspace`, F695).

    *clear_stale_lock* (F1197, AW-152): the caller found no run of this agent or task live, so a
    stale `index.lock` in the checkout this turn gets is cleared before the Hub's own git there --
    the switch back, the catch-up merges, their snapshot -- and one that stays is refused naming
    it (`clear_stale_index_lock`). Off, the checkout's locks are left to whoever holds them.

    *catch_up_to* (F607): on the agent arm, the integration base the agent's own worktree is
    brought up to first (`catch_up_agent_worktree`). Ignored for a task checkout, a read-only
    agent and a project that is not a repository, none of which is the agent's own worktree.

    The workspace is keyed by what the turn is **about**, not by who is running it: a turn bound to
    a task executes in that task's own checkout, and a turn bound to nothing executes in the
    agent's, exactly as every turn did before per-task isolation. The per-agent workspace is not
    legacy — it is the workspace for work that is not a task, which is a permanent category
    (`db/models.py`: "unbound is legitimate" of `Run.task_id`).

    **`resolve_agent_workspace` is still the only implementation of the unbound answer.** This
    function delegates to it rather than restating it, which is what keeps "read-only agents share
    the project checkout" and "a project that is not a repository has no isolation to offer" from
    acquiring a second, divergent copy. The two guards below are read as *which scheme applies*,
    and both send the turn to that single implementation:

    - a read-only agent shares the project checkout whether or not it is bound to a task
      (`is_writing_agent` keeps precedence, task 4.7): a task checkout it may not write to would be
      an empty gesture, and reviewing agents legitimately read the project directory;
    - a project directory that is not a git repository still runs the turn in place rather than
      refusing it (task 4.8) — there is no isolation on offer for a task any more than for an
      agent, and refusing would be a total outage on a shape this product supports.

    `base` and `prerequisites` are **plain values**, resolved by the Hub layer and passed in: this
    module is independent of the DB/session layer by design (see the module docstring). A task id
    with no base is a programming error rather than a fallback, and says so — silently substituting
    `HEAD` would cut the branch from wherever the operator's checkout happened to be sitting, which
    is precisely the option D1 rejected.
    """
    if not takes_task_workspace(repo_root, config, task_id):
        if takes_thread_workspace(repo_root, config, thread):
            # FR-13: a chat with a worktree of its own works there, on its own branch, cut from
            # the main branch at its first writing turn and caught up by the agent arm's rule.
            assert thread is not None  # narrowed by `takes_thread_workspace`
            if not catch_up_to:
                raise ValueError(f"a thread workspace for {thread} needs a base to be cut from")
            seed_repo_excludes(repo_root)
            if clear_stale_lock:
                clear_stale_index_lock(thread_worktree_path(repo_root, agent, thread))
            path = ensure_thread_worktree(repo_root, agent, thread, catch_up_to)
            left_behind = catch_up_agent_worktree(repo_root, path, catch_up_to)
            if left_behind is not None:
                logger.info(
                    "%s's thread %s was not brought up to date: %s", agent, thread, left_behind
                )
            return ResolvedWorkspace(path)
        if clear_stale_lock and is_writing_agent(config):
            clear_stale_index_lock(worktree_path(repo_root, agent))
        workspace = resolve_agent_workspace(repo_root, agent, config)
        if catch_up_to and workspace != repo_root:
            left_behind = catch_up_agent_worktree(repo_root, workspace, catch_up_to)
            if left_behind is not None:
                logger.info("%s's worktree was not brought up to date: %s", agent, left_behind)
        return ResolvedWorkspace(workspace)
    if base is None:
        raise ValueError(f"a task workspace for {task_id} needs a base to be cut from")
    # `resolve_agent_workspace` seeds these on the path above, and states why it does it there
    # rather than only at registration. The task path is the same funnel and needs the same
    # seeding, before there is anything to ignore.
    seed_repo_excludes(repo_root)
    if clear_stale_lock:
        clear_stale_index_lock(task_checkout_path(repo_root, task_id))
    # Through `ensure_task_worktree`, the seam the suite stubs (conftest), with the replacement
    # sentence collected from what that call just provisioned.
    path = ensure_task_worktree(repo_root, task_id, base, prerequisites, approved, names=names)
    replaced = _replaced_notes.pop(str(path), None)
    notes: List[str] = [replaced] if replaced else []
    # F695: an approved prerequisite whose merge conflicted was left for the author, who is told --
    # and told differently when it started that merge and left it unfinished.
    if not approved:
        return ResolvedWorkspace(path, tuple(notes), replaced_note=replaced)
    pending = unmerged_prerequisites(path, approved)
    merging = _merge_head(path)
    started = next((entry for entry in pending if entry.commit_sha == merging), None)
    if started is not None:
        notes.append(unfinished_merge_note(started, unresolved_merge_paths(path), names))
        pending = [entry for entry in pending if entry is not started]
    if pending:
        notes.append(prerequisite_merge_note(task_id, pending, names))
    return ResolvedWorkspace(path, tuple(notes), replaced_note=replaced)


def takes_thread_workspace(repo_root: Path, config: Dict[str, Any], thread: Optional[str]) -> bool:
    """Whether an untasked turn of a chat with its own worktree works in that worktree (FR-13).

    The same guards as `takes_task_workspace`: a read-only agent shares the project checkout and a
    project that is not a repository has nothing to cut a worktree from, thread or no thread.
    """
    return thread is not None and is_writing_agent(config) and is_git_repo(repo_root)


def turn_branch_name(
    repo_root: Path,
    agent: str,
    config: Dict[str, Any],
    *,
    task_id: Optional[str] = None,
    thread: Optional[str] = None,
) -> str:
    """The branch `resolve_turn_workspace` would put this turn on. Pure — provisions nothing.

    Exists so the *text* an agent is handed about its own workspace is derived from the same
    dispatch that chose the workspace, rather than from a second copy of the rule (task 6.5).
    The second copy is not hypothetical: `api/v1/agents.py` hardcoded `branch_name(agent)` and
    told every task-bound turn it was on a branch it was not on, from phase 4B until this.

    Asks `takes_task_workspace` for exactly the reason that function's own docstring gives, so a
    read-only agent, a non-repository project and a grandfathered task are answered here the same
    way they are answered there. Returns the agent branch for all of them, which is the branch
    those turns are on.
    """
    if not takes_task_workspace(repo_root, config, task_id):
        if takes_thread_workspace(repo_root, config, thread):
            assert thread is not None  # narrowed by `takes_thread_workspace`
            return thread_branch_name(agent, thread)
        return branch_name(agent)
    assert task_id is not None  # narrowed by `takes_task_workspace`
    return task_branch_name(task_id)


def task_id_of(worktree: Path) -> Optional[str]:
    """The task whose checkout *worktree* is, or `None` for any other directory. Pure.

    Derived from the directory rather than passed in, so a statement about a checkout cannot
    disagree with the checkout it is about — `snapshot_worktree` names the task in its commit
    message on the strength of this, and the commit lands in this very directory.
    """
    parent = worktree.parent
    if parent.name != "tasks" or parent.parent.name != ".agentweave":
        return None
    return worktree.name if _TASK_ID_RE.fullmatch(worktree.name) else None


def _has_uncommitted_changes(worktree: Path) -> bool:
    result = _run_git(worktree, "status", "--porcelain")
    return bool(result.stdout.strip())


def _unstage_new_gitlinks(worktree: Path) -> None:
    """Take back the gitlinks `add -A` just staged for nested repositories HEAD does not track."""
    raw = _run_git(worktree, "diff", "--cached", "--raw", "--no-renames", "-z").stdout
    fields = raw.split("\0")
    for header, path in zip(fields[::2], fields[1::2], strict=False):
        modes = header.split()[:2]
        if modes == [":000000", "160000"]:
            logger.warning("not snapshotting %s in %s: it is a nested repository", path, worktree)
            _run_git(worktree, "reset", "-q", "--", path)


def snapshot_worktree(
    worktree: Path, agent: str, *, message: Optional[str] = None, clear_stale_lock: bool = False
) -> Optional[str]:
    """Commit any dirty working-tree state in *worktree* onto the agent's own branch.

    Best-effort, internal safety net — not a user-facing commit meant to pass a
    project's own review gates, hence `--no-verify`: a project's commit-msg/pre-commit
    hook blocking this would silently strand the agent's own work uncommitted, which is
    exactly what this function exists to prevent. Returns the new commit SHA, or `None`
    if there was nothing to commit.

    *message* overrides the default subject for callers whose checkout does not belong to an
    agent's turn — `release_task_worktree`, whose branch belongs to a task. Keyword-only so the
    existing positional call sites cannot acquire one by accident.

    The default subject names the task when the checkout is a task's (task 6.7). A task branch
    accumulates a snapshot per turn and, before this, every one of them read `Auto-snapshot:
    builder's turn` — identical subjects on the only per-commit statement of what a turn was, on
    the branch where several agents' turns can land in sequence. Read off the directory via
    `task_id_of` rather than threaded from the trigger, so the two call sites there cannot pass
    one task's id while committing in another's checkout.

    **An unfinished merge with conflicts still in it is left alone** (F695): `add -A` would stage
    the conflict markers and `commit` would conclude the merge with them, making a broken file
    permanent history on the task's branch and hiding that the merge was never done. The next turn
    is told instead (`resolve_turn_workspace`). A merge whose conflicts are all resolved is
    committed like any other dirty state, which concludes it.

    **Only a linked worktree is snapshotted, and only what it holds** (F1082). A directory with no
    `.git` of its own has git walk up to the enclosing checkout: the leftover of a removed task
    worktree, kept by Windows as a turn's working directory, once put 36 of the main checkout's
    untracked files on master. There `.git` is absent, and in a main checkout it is a directory; a
    linked worktree's is a file. A nested repository would be committed as a gitlink to a commit
    nobody else has, so it stays out; a submodule the project already tracks is the turn's to move.

    *clear_stale_lock* (F1197, AW-152): the caller found no other run of this agent or task live,
    so a stale `index.lock` is cleared before `add -A`, and one that stays is refused naming it
    (`CheckoutLockedError`) rather than failing as an anonymous git error.
    """
    if not (worktree / ".git").is_file():
        logger.warning("not snapshotting %s: it is not a linked worktree of its own", worktree)
        return None
    unresolved = unresolved_merge_paths(worktree)
    if unresolved:
        logger.info(
            "not snapshotting %s: its merge is unfinished, still conflicted in %s",
            worktree,
            ", ".join(unresolved),
        )
        return None
    # A merge resolved by keeping this side's file leaves the tree equal to HEAD: nothing is dirty
    # and nothing is staged, yet the merge is still open (F747). It is concluded like any other.
    concluding = _is_mid_merge(worktree)
    if not concluding and not _has_uncommitted_changes(worktree):
        return None
    if clear_stale_lock:
        clear_stale_index_lock(worktree)
    _run_git(worktree, "add", "-A")
    _unstage_new_gitlinks(worktree)
    staged = _run_git(worktree, "diff", "--cached", "--name-only")
    if not concluding and not staged.stdout.strip():
        return None
    if message is None:
        task_id = task_id_of(worktree)
        message = (
            f"Auto-snapshot: {agent}'s turn on {task_id}"
            if task_id
            else f"Auto-snapshot: {agent}'s turn"
        )
    _run_git(
        worktree,
        "-c",
        f"user.name={COMMIT_IDENTITY[0]}",
        "-c",
        f"user.email={COMMIT_IDENTITY[1]}",
        "commit",
        "--no-verify",
        "-m",
        message,
    )
    sha = _run_git(worktree, "rev-parse", "HEAD")
    return sha.stdout.strip()


def files_changed_in(worktree: Path, sha: str) -> List[str]:
    """Paths touched by *sha*, sorted. Empty when the commit cannot be read.

    `git show --name-only` rather than a `sha^..sha` diff, because the first commit on a fresh
    agent branch has no parent and a diff against `sha^` fails outright on it.

    Best-effort by design: a checkpoint that reports no changed files because a commit was
    garbage-collected is wrong, but a checkpoint that fails to exist because of it is worse.
    """
    result = _run_git(worktree, "show", "--pretty=format:", "--name-only", sha, check=False)
    if result.returncode != 0:
        return []
    return sorted({line.strip() for line in result.stdout.splitlines() if line.strip()})


def files_committed_between(
    repo_root: Path, branch: str, since: datetime, until: Optional[datetime]
) -> List[str]:
    """Paths touched by commits on *branch* made from *since* to *until*, sorted (F775).

    The agent's own commits: one told to commit leaves a clean tree, so the Hub's end-of-turn
    snapshot finds nothing and records no sha, and only the branch remembers the work. Read from
    *repo_root* for the reason `checkpoints._files_from_runs` gives (shared object database, and
    refs, so a removed checkout still answers). Empty when the branch is gone or unreadable.

    Commit time is the only link between a commit and a turn, so two turns sharing one branch
    at once each see the other's commits: a union is the right answer for a checkpoint, an exact
    attribution is not claimed.
    """
    args = ["log", branch, "--no-merges", "--pretty=format:", "--name-only"]
    # Whole seconds: git compares committer dates at that grain, and a commit made in the
    # second a turn began is the turn's.
    args.append("--since=" + since.astimezone(timezone.utc).replace(microsecond=0).isoformat())
    if until is not None:
        args.append("--until=" + until.astimezone(timezone.utc).isoformat())
    result = _run_git(repo_root, *args, "--", check=False)
    if result.returncode != 0:
        return []
    return sorted({line.strip() for line in result.stdout.splitlines() if line.strip()})


def _commits_not_on_head(repo_root: Path, branch: str) -> List[str]:
    result = _run_git(repo_root, "rev-list", f"HEAD..{branch}", check=False)
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


@dataclass
class ReleaseResult:
    released: bool
    branch: str
    had_uncommitted_changes: bool = False
    snapshot_commit: Optional[str] = None
    unmerged_commits: List[str] = field(default_factory=list)
    #: Whether this agent also had a review checkout, and it was removed (task 1.4). Independent of
    #: `released`: an agent that only ever reviewed has one of these and no working worktree.
    review_checkout_released: bool = False
    #: Why a checkout that exists was left in place (F746); `None` when nothing was held back.
    kept_reason: Optional[str] = None

    @property
    def has_unmerged_work(self) -> bool:
        return bool(self.unmerged_commits)


def _release_nested_mends(repo_root: Path, path: Path) -> Optional[str]:
    """Remove the mend checkouts nested in the worktree at *path*, each properly, before it goes.

    `git worktree remove --force` of the outer worktree would delete a nested mend checkout with
    whatever edits are in it and leave its registration behind. So each is removed on its own:
    its links first, then `git worktree remove` **without** force, which refuses a checkout with
    uncommitted edits. Returns why the outer worktree must stay (naming what is held), or `None`
    when no mend is left in it.
    """
    mends = path / ".agentweave" / "mends"
    if not mends.is_dir() or is_link(mends):
        return None
    held: List[str] = []
    for entry in sorted(mends.iterdir()):
        if remove_links_in(entry):
            held.append(f"{entry.name} (a link in it could not be removed)")
            continue
        removed = _run_git(repo_root, "worktree", "remove", str(entry), check=False)
        if removed.returncode != 0:
            held.append(f"{entry.name} ({removed.stderr.strip()[:200] or 'not removed'})")
            continue
        _run_git(repo_root, "worktree", "prune", check=False)
        if entry.name.startswith("task-") and _resolves(repo_root, f"refs/heads/mend/{entry.name}"):
            _run_git(repo_root, "branch", "-d", f"mend/{entry.name}", check=False)
    if not held:
        return None
    return "its mender's mend checkout(s) still hold work and were left in place: " + "; ".join(
        held
    )


def release_worktree(repo_root: Path, agent: str) -> ReleaseResult:
    """Release *agent*'s worktree (task 5.4): remove the checkout directory, but
    never the branch, and never silently — any uncommitted change is snapshotted
    onto the branch first, and any commit the branch carries beyond the primary
    checkout's HEAD is reported back, not discarded.

    The agent's *review* checkout goes too (task 1.4), and goes first, because it is released
    unconditionally: an agent that has only ever reviewed has one of those and no working worktree
    at all, so releasing it after the early return below would never happen for exactly the agent
    that needs it.
    """
    path = worktree_path(repo_root, agent)
    branch = branch_name(agent)

    review_released = release_review_checkout(repo_root, agent)

    if not path.exists():
        return ReleaseResult(
            released=False, branch=branch, review_checkout_released=review_released
        )

    held = _release_nested_mends(repo_root, path)
    if held:
        return ReleaseResult(
            released=False,
            branch=branch,
            review_checkout_released=review_released,
            kept_reason=held,
        )

    had_uncommitted = _has_uncommitted_changes(path)
    snapshot_commit = snapshot_worktree(path, agent) if had_uncommitted else None

    remove_worktree(repo_root, path)

    unmerged = _commits_not_on_head(repo_root, branch)
    return ReleaseResult(
        released=True,
        branch=branch,
        had_uncommitted_changes=had_uncommitted,
        snapshot_commit=snapshot_commit,
        unmerged_commits=unmerged,
        review_checkout_released=review_released,
    )


def release_task_worktree(
    repo_root: Path, task_id: str, *, name: Optional[str] = None
) -> ReleaseResult:
    """Release *task_id*'s checkout (design D5): remove the directory, keep the branch.

    The per-task counterpart of `release_worktree`, and it keeps the same guarantees for the same
    reasons — any uncommitted change is snapshotted onto the task branch first, and every commit
    the branch carries beyond the primary checkout's HEAD is reported rather than discarded. What
    bounds the disk is the *checkout*; the branch is the record of what the task did, and deleting
    it would destroy the history an operator reads after the fact.

    Returns a `ReleaseResult` like `release_worktree`, with `review_checkout_released` always
    false: review checkouts are keyed by the reviewing agent, not by a task, so there is never
    one to release here.

    **A checkout whose merge is half-resolved is kept** (F746): the snapshot declines to commit it
    (F695), so removing the directory would be the only copy of the author's partial resolution
    going. `released` is `False` and `kept_reason` names the paths.
    """
    path = task_checkout_path(repo_root, task_id)
    branch = task_branch_name(task_id)

    if not path.exists():
        return ReleaseResult(released=False, branch=branch)

    # The snapshot declines a merge that still has conflicts in it (F695), so removing the checkout
    # here would be the only copy of the author's partial resolution going with it. Kept instead:
    # the next turn on the task is told about the merge, and a release after it is resolved works.
    unresolved = unresolved_merge_paths(path)
    if unresolved:
        return ReleaseResult(
            released=False,
            branch=branch,
            kept_reason=("its merge is unfinished, still conflicted in " + ", ".join(unresolved)),
        )

    had_uncommitted = _has_uncommitted_changes(path)
    snapshot_commit = (
        snapshot_worktree(path, task_id, message=f"Auto-snapshot: {name or task_id}")
        if had_uncommitted
        else None
    )

    remove_worktree(repo_root, path)

    return ReleaseResult(
        released=True,
        branch=branch,
        had_uncommitted_changes=had_uncommitted,
        snapshot_commit=snapshot_commit,
        unmerged_commits=_commits_not_on_head(repo_root, branch),
    )


@dataclass
class DiscardResult:
    """What became of a deleted task's checkout and branch (F828)."""

    task_id: str
    branch: str
    #: The checkout and the branch are gone.
    discarded: bool = False
    #: Commits on the branch that the primary checkout's HEAD does not have.
    unmerged_commits: int = 0
    #: The checkout holds edits that were never committed.
    uncommitted: bool = False
    #: Why a half-resolved merge held the checkout back, when it did.
    kept_reason: Optional[str] = None

    @property
    def kept(self) -> bool:
        return not self.discarded and bool(
            self.unmerged_commits or self.uncommitted or self.kept_reason
        )


def discard_task_checkout(repo_root: Path, task_id: str) -> DiscardResult:
    """Remove a *deleted* task's checkout and branch, unless they hold work nothing else has.

    The counterpart of `release_task_worktree` for a task that no longer exists: there is no
    reopened task to resume the branch, so leaving it only lists a checkout under an id that 404s.
    Work is never discarded, though -- a branch with a commit the primary checkout's HEAD lacks,
    a checkout with uncommitted edits, or a half-resolved merge keeps the checkout *and* the
    branch, and the result says how much is there so the caller can tell the operator.
    """
    path = task_checkout_path(repo_root, task_id)
    branch = task_branch_name(task_id)
    unmerged = len(_commits_not_on_head(repo_root, branch))
    unresolved = unresolved_merge_paths(path) if path.exists() else []
    uncommitted = path.exists() and _has_uncommitted_changes(path)
    if unmerged or uncommitted or unresolved:
        return DiscardResult(
            task_id=task_id,
            branch=branch,
            unmerged_commits=unmerged,
            uncommitted=uncommitted,
            kept_reason=(
                "its merge is unfinished, still conflicted in " + ", ".join(unresolved)
                if unresolved
                else None
            ),
        )
    if path.exists():
        remove_worktree(repo_root, path)
    if _resolves(repo_root, branch):
        _run_git(repo_root, "branch", "-D", branch)
    return DiscardResult(task_id=task_id, branch=branch, discarded=True)


#: The branch a mend is built on, named in the mender's brief (`stalls.brief`) and used by the Hub
#: when it lands the resolution (`task_transition_service._integrate_task`).
MEND_BRANCH_PREFIX = "mend/"


def mend_branch_name(task_id: str) -> str:
    validate_task_id(task_id)
    return f"{MEND_BRANCH_PREFIX}{task_id}"


def mend_checkout_path(repo_root: Path, agent: str, task_id: str) -> Path:
    """Where *agent* builds the mend of *task_id*: a scratch checkout **inside the agent's own
    workspace**, not beside it. The Hub only lets an agent write inside its workspace, so a sibling
    directory would put every edit of a mend in front of the operator; the nested one is hidden
    from the agent's own `git status` by the Hub's exclude rules (`repo_hygiene`). Pure."""
    validate_task_id(task_id)
    return worktree_path(repo_root, agent) / ".agentweave" / "mends" / task_id


def ensure_mend_checkout(repo_root: Path, agent: str, task_id: str, commit: str) -> Path:
    """The scratch checkout *agent* mends *task_id* in, on `mend/<task-id>` cut from *commit*.

    A mend used to be a `git checkout -B mend/<id>` in the mender's own checkout, which left it on
    the mend branch: every later turn was refused until the operator switched it back by hand. Here
    the mender's own checkout is only ever the parent of the scratch one, so it never moves, and an
    abandoned mend leaves a directory the Hub knows how to remove (`release_mend_checkout`).

    Idempotent: a mend already under way is handed back as it is. A branch left by an earlier mend
    that carries commits *commit* lacks is resumed rather than reset.
    """
    seed_repo_excludes(repo_root)
    found = _run_git(
        repo_root, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", check=False
    )
    resolved = found.stdout.strip()
    if found.returncode != 0 or not resolved:
        raise IsolationUnavailableError(f"commit {commit} is not present in this repository")
    ensure_worktree(repo_root, agent)
    path = mend_checkout_path(repo_root, agent, task_id)
    branch = mend_branch_name(task_id)
    if os.path.lexists(path):
        record = _registered_worktree_record(repo_root, path) if not is_link(path) else None
        if record is not None and record.get("branch") == f"refs/heads/{branch}":
            return path
        raise IsolationUnavailableError(
            f"refusing existing path {path}: it is not the registered git worktree for the mend "
            f"branch {branch}. It lies inside {agent}'s own workspace; remove it once anything in "
            "it is salvaged."
        )
    _run_git(repo_root, "worktree", "prune", check=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    branch_exists = _resolves(repo_root, f"refs/heads/{branch}")
    carries_work = (
        branch_exists
        and _run_git(
            repo_root, "merge-base", "--is-ancestor", branch, resolved, check=False
        ).returncode
        != 0
    )
    if carries_work:
        _run_git(
            repo_root, "worktree", "add", str(path), branch, timeout=_WORKTREE_ADD_TIMEOUT_SECONDS
        )
    else:
        _run_git(
            repo_root,
            "worktree",
            "add",
            "-B",
            branch,
            str(path),
            resolved,
            timeout=_WORKTREE_ADD_TIMEOUT_SECONDS,
        )
    _symlink_shared_dependencies(repo_root, path)
    return path


def release_mend_checkout(repo_root: Path, agent: str, task_id: str) -> bool:
    """Remove the scratch checkout of *task_id*'s mend, whether it landed or was abandoned.

    Returns whether there was one. The branch goes with it where it is merged into the main
    checkout's HEAD (`branch -d`, which refuses otherwise), so a landed mend leaves nothing, and a
    mend abandoned with commits keeps the branch as the record of them. Nothing here touches the
    agent's own checkout.
    """
    try:
        path = mend_checkout_path(repo_root, agent, task_id)
        branch = mend_branch_name(task_id)
    except ValueError:
        return False
    existed = os.path.lexists(path)
    if existed:
        remove_worktree(repo_root, path, check=False, fallback=True)
    _run_git(repo_root, "worktree", "prune", check=False)
    if _resolves(repo_root, f"refs/heads/{branch}"):
        _run_git(repo_root, "branch", "-d", branch, check=False)
    return existed


@dataclass(frozen=True)
class WorkspaceBranch:
    """One currently registered Hub-owned checkout, and what it belongs to.

    `kind` is `"agent"` or `"task"`; `name` is the agent's name or the task's id. Keyed by
    *workspace* rather than by agent because a branch is no longer one per agent (design D6) —
    see `list_workspace_branches`.
    """

    kind: str
    name: str
    branch: str
    path: Path
    #: The agent a `"thread"` checkout belongs to (its `name` is the thread); None for the others,
    #: whose `name` already says whose they are.
    agent: Optional[str] = None


def list_workspace_branches(repo_root: Path) -> List[WorkspaceBranch]:
    """Every Hub-owned checkout git currently has registered: agent, task and thread alike.

    Two filters used to drop task checkouts here, not one, and relaxing either alone would have
    left them invisible (task 6.1): the `_AGENT_NAME_RE` match on what follows
    `refs/heads/agentweave/`, which `task/<id>` fails on the `/`, and the comparison of the
    registered path against `worktree_path(repo_root, agent)`, which a path under
    `.agentweave/tasks/` fails too. Both are still applied — per namespace, against the path that
    namespace's own pure function predicts, so a checkout registered somewhere unexpected is still
    excluded rather than reported under a name it does not occupy.

    Excludes retained branches (a branch with no checkout) and review checkouts (detached, so no
    branch record at all), exactly as before.
    """
    result = _run_git(repo_root, "worktree", "list", "--porcelain")
    found: List[WorkspaceBranch] = []
    record: Dict[str, str] = {}

    def append_record() -> None:
        ref = record.get("branch", "")
        thread_prefix = f"refs/heads/{THREAD_BRANCH_PREFIX}"
        if ref.startswith(thread_prefix):
            # FR-17: a chat's own worktree, at the path its own pure function predicts.
            agent, _, thread = ref[len(thread_prefix) :].partition("/")
            try:
                expected = thread_worktree_path(repo_root, agent, thread).resolve()
            except ValueError:
                return
            if Path(record.get("worktree", "")).resolve() == expected:
                found.append(
                    WorkspaceBranch(
                        kind="thread",
                        name=thread,
                        branch=ref[len("refs/heads/") :],
                        path=expected,
                        agent=agent,
                    )
                )
            return
        prefix = f"refs/heads/{BRANCH_PREFIX}"
        if not ref.startswith(prefix):
            return
        actual = Path(record.get("worktree", "")).resolve()
        suffix = ref[len(prefix) :]
        if suffix.startswith("task/"):
            task_id = suffix[len("task/") :]
            if not _TASK_ID_RE.fullmatch(task_id):
                return
            own = task_worktree_path(repo_root, task_id).resolve()
            # A replacement made beside a left-behind folder is the task's checkout too (FR-11).
            if actual == own or (
                actual.parent == own.parent
                and actual.name.startswith(own.name)
                and _REPLACEMENT_SUFFIX_RE.match(actual.name[len(own.name) :]) is not None
            ):
                found.append(
                    WorkspaceBranch(
                        kind="task", name=task_id, branch=ref[len("refs/heads/") :], path=actual
                    )
                )
            return
        if not _AGENT_NAME_RE.fullmatch(suffix):
            return
        if actual == worktree_path(repo_root, suffix).resolve():
            found.append(
                WorkspaceBranch(
                    kind="agent", name=suffix, branch=ref[len("refs/heads/") :], path=actual
                )
            )

    for raw_line in [*result.stdout.splitlines(), ""]:
        line = raw_line.strip()
        if not line:
            append_record()
            record = {}
            continue
        key, _, value = line.partition(" ")
        record[key] = value
    return sorted(found, key=lambda w: (w.kind, w.name))


def list_agent_branches(repo_root: Path) -> List[str]:
    """Return agents with a currently registered checkout, excluding retained branches.

    The agent-kind half of `list_workspace_branches`, kept as the answer to a question that is
    still asked — "which *agents* are provisioned" — rather than as a compatibility shim.
    """
    return [w.name for w in list_workspace_branches(repo_root) if w.kind == "agent"]


@dataclass
class ConflictReport:
    """Two diverging workspaces and the paths they disagree on.

    `workspaces`, not `agents`: two of the branches that can now conflict belong to tasks rather
    than to agents, and one task's branch can conflict with another's while both are held by the
    same agent. A pair of agent names cannot express that — it would have named the same agent
    twice, or dropped the report for want of a second name.
    """

    workspaces: Tuple[WorkspaceBranch, WorkspaceBranch]
    paths: List[str]


def _merge_tree_conflicts(repo_root: Path, branch_a: str, branch_b: str) -> List[str]:
    """Test-merge two branches with `git merge-tree` — plumbing that touches
    neither the working tree nor the index of any checkout — and return the
    conflicted paths, or an empty list if the merge would be clean.
    """
    result = _run_git(
        repo_root, "merge-tree", "--write-tree", "--name-only", branch_a, branch_b, check=False
    )
    if result.returncode == 0:
        return []
    paths: List[str] = []
    # First stdout line is the (partial, conflicted) tree OID; conflicted paths
    # follow, one per line, until the blank line preceding git's human-readable
    # "Auto-merging"/"CONFLICT" messages.
    for line in result.stdout.splitlines()[1:]:
        if not line.strip():
            break
        paths.append(line.strip())
    return paths


#: `WorkspaceBranch.kind` for the branch the work merges into. Not a checkout the Hub owns, so its
#: `name` is the branch itself and its `path` the project root.
MAIN_BRANCH_KIND = "main"


def _resolves(repo_root: Path, ref: Optional[str]) -> bool:
    return (
        bool(ref) and _run_git(repo_root, "rev-parse", "--verify", ref, check=False).returncode == 0
    )


def retained_task_branches(
    repo_root: Path, task_ids: Iterable[str], main_branch: Optional[str]
) -> List[WorkspaceBranch]:
    """Task branches whose checkout was released but whose work has not reached *main_branch*.

    F246: `release_task_workspace` removes a finished task's checkout and keeps its branch on
    purpose -- it is the record of the work and what a reopened task resumes from -- and
    `list_workspace_branches` lists checkouts, so the branch dropped out of the conflict check the
    moment the task ended, while the Hub's own release event warned it held unmerged commits.

    Only *task_ids* are considered: the caller decides which tasks' work is still meant to land
    (the route excludes rejected ones). A branch whose commits are all in *main_branch* has landed
    and is left out. With no resolvable main branch nothing is retained: nothing could be called
    landed, so every approved branch would stay in the check forever and report its successors as
    conflicts -- the same reason F245 checks nothing against a main branch it was not given (the
    round's review). `path` is where the checkout would be, since there is none.
    """
    wanted = set(task_ids)
    if not wanted or not _resolves(repo_root, main_branch):
        return []
    listed = _run_git(
        repo_root,
        "for-each-ref",
        "--format=%(refname:short)",
        f"refs/heads/{TASK_BRANCH_PREFIX}",
        check=False,
    )
    checked_out = {workspace.branch for workspace in list_workspace_branches(repo_root)}
    retained: List[WorkspaceBranch] = []
    for branch in sorted(listed.stdout.split()):
        task_id = branch[len(TASK_BRANCH_PREFIX) :]
        if task_id not in wanted or branch in checked_out:
            continue
        ahead = _run_git(repo_root, "rev-list", "--count", f"{main_branch}..{branch}", check=False)
        if ahead.returncode != 0 or ahead.stdout.strip() == "0":
            continue
        retained.append(
            WorkspaceBranch(
                kind="task",
                name=task_id,
                branch=branch,
                path=task_worktree_path(repo_root, task_id),
            )
        )
    return retained


def detect_conflicts(
    repo_root: Path,
    main_branch: Optional[str] = None,
    retained: Sequence[WorkspaceBranch] = (),
) -> List[ConflictReport]:
    """Pairwise-check every currently-provisioned Hub-owned branch against every
    other's, surfacing which workspaces diverge and on which files
    (hub-native-runtime's "Divergent changes surface as a conflict" scenario).

    Task branches are included (task 6.2). They are where the work actually is once a project is
    on per-task isolation, so a check that walked agent branches only would have gone quiet on a
    project doing everything through tasks — reporting no conflicts because it was looking at the
    empty half of the namespace.

    Each workspace is also checked against *main_branch*, the branch integration merges into
    (F245). That was the conflict an operator most needs — *this work will not merge* — and the
    check structurally could not report it, because the base is not a Hub-owned checkout and so
    was never one of a pair; the first anyone heard of it was integration failing at approval.
    Those reports come first, with the main branch as their first workspace. `None` (the project
    has not accepted a main branch) or a branch that does not resolve checks nothing against it:
    `detect_main_branch` is a suggestion, and a conflict against a guessed base is not a fact.

    *retained* adds branches with no checkout (`retained_task_branches`, F246) to every check.
    """
    workspaces = [*list_workspace_branches(repo_root), *retained]
    reports: List[ConflictReport] = []
    if main_branch and _resolves(repo_root, main_branch):
        base = WorkspaceBranch(
            kind=MAIN_BRANCH_KIND, name=main_branch, branch=main_branch, path=repo_root
        )
        for workspace in workspaces:
            paths = _merge_tree_conflicts(repo_root, main_branch, workspace.branch)
            if paths:
                reports.append(ConflictReport(workspaces=(base, workspace), paths=paths))
    for i in range(len(workspaces)):
        for j in range(i + 1, len(workspaces)):
            a, b = workspaces[i], workspaces[j]
            paths = _merge_tree_conflicts(repo_root, a.branch, b.branch)
            if paths:
                reports.append(ConflictReport(workspaces=(a, b), paths=paths))
    return reports
