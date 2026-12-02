"""The local main and the remote's main are kept at one commit (`local-and-github-main-stay-in-sync`,
D1, D2, D3, D5, D6, D8, D9).

A **sync** is three steps on the project's main branch, all inside the serialized git lane
(`blocking.run_serialized`, D2), so no worktree creation, merge or landing moves a branch between
its fetch and its push:

1. **look**: fetch the remote's main into `refs/remotes/<remote>/<main>` and compare;
2. **bring in**: the remote ahead and the local main holding nothing it lacks -> the local main is
   set to the remote's (`update-ref` where main is checked out nowhere, `merge --ff-only` in a clean
   checkout; never in a checkout holding uncommitted changes, FR-9);
3. **send out**: the local main ahead -> pushed with a lease naming the remote tip it was compared
   with (FR-6); both moved -> the remote's main is merged into the local one with plumbing and the
   merge pushed, then the local main moved to it, when the merge is clean (no checks run on it, the
   operator's choice); a conflict moves neither and records a `split` naming the files (FR-7).

Nothing here ever force-pushes: a lease refusal is the remote having moved, and the sync looks
again (at most `LEASE_ATTEMPTS` times). Any other refused push is classified (D6, `classify`):
`unreachable` and `credentials` heal and are tried at every timed sync; `protected` and `rejected`
do not and are only shown.

A project's remote is `origin` when it has one, else its only remote, read per sync (D5). A project
with no remote, no main branch, or `Project.main_sync` off does no sync at all, makes no network
call, and has no sync state (FR-12). The setting's default follows PR landing (D9, migration 0199).

**One state** (D8): every sync writes the project's `main_sync_state` row, and whenever its `state`,
`local` or `remote_tip` changes one `main_sync` event carries the whole object. The routes read it
(`current`).

**When** (D3): before a task's checkout is created (`before_start`), on every `TIMED_EVERY`th look of
the main watch (5 minutes) and right after a move the Hub did not make (`main_watch.after_look`), and
on Sync now. Moves a sync makes are noted as the Hub's own (`main_watch.note_own_merge`), so the
watch raises no notice for them.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Dict, List, Optional, Set, Tuple

from . import traces

logger = logging.getLogger(__name__)

EVENT = "main_sync"

EQUAL = "equal"
SYNCING = "syncing"
BEHIND = "behind"
AHEAD = "ahead"
SPLIT = "split"
UNREACHABLE = "unreachable"
CREDENTIALS = "credentials"
PROTECTED = "protected"
REJECTED = "rejected"
DIRTY = "dirty"
STATES = (
    EQUAL,
    SYNCING,
    BEHIND,
    AHEAD,
    SPLIT,
    UNREACHABLE,
    CREDENTIALS,
    PROTECTED,
    REJECTED,
    DIRTY,
)
#: A push refused because the remote's main is no longer the tip the lease named (D6 -> D4).
LEASE = "lease"
#: States a sync's verdict holds while the two tips it was made on stand: a look cannot see them.
_VERDICTS = frozenset({UNREACHABLE, CREDENTIALS, PROTECTED, REJECTED, SPLIT})
#: States retried at every timed sync (D6); `protected` and `rejected` wait for the operator.
RETRIED = frozenset({UNREACHABLE, CREDENTIALS})

#: How many times one sync looks again after its push was refused by the lease.
LEASE_ATTEMPTS = 3
#: The main watch's looks between timed syncs: 10 x 30 s, the 5 minutes of D3.
TIMED_EVERY = 10

GIT_TIMEOUT_SECONDS = 60
NETWORK_TIMEOUT_SECONDS = 180
#: The most first-parent commits of one bring-in noted as the Hub's own move.
_NOTED_MAX = 1000


@dataclass
class SyncState:
    """The project's local main against its remote's, as one sync (or look) left it."""

    branch: str = ""
    remote: str = ""
    local: Optional[str] = None
    remote_tip: Optional[str] = None
    local_only: int = 0
    remote_only: int = 0
    state: str = EQUAL
    reason: str = ""
    conflicting_files: List[str] = field(default_factory=list)
    last_synced_at: Optional[datetime] = None
    #: The local main was moved by this sync.
    updated: bool = False
    #: The remote's main was moved by this sync's push.
    pushed: bool = False
    #: Commits this sync moved the local main across, noted as the Hub's own (D3).
    moved_through: List[str] = field(default_factory=list)

    @property
    def behind(self) -> bool:
        """The remote's main holds commits the local main does not (the old `MainState.behind`)."""
        return self.remote_only > 0

    def view(self) -> Dict[str, Any]:
        synced = self.last_synced_at
        if synced is not None and synced.tzinfo is None:
            synced = synced.replace(tzinfo=timezone.utc)
        return {
            "branch": self.branch,
            "remote": self.remote,
            "local": self.local,
            "remote_tip": self.remote_tip,
            "local_only": self.local_only,
            "remote_only": self.remote_only,
            "state": self.state,
            "reason": self.reason or None,
            "conflicting_files": list(self.conflicting_files),
            "last_synced_at": synced.isoformat() if synced is not None else None,
            "behind": self.behind,
            "updated": self.updated,
            "can_update": self.behind and self.state == BEHIND and not self.reason,
        }


# --- git ------------------------------------------------------------------------------------------


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return traces.run(
            ["git", *args],
            ok_codes=(0, 1, 2, 128),
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(args, 1, "", f"{type(exc).__name__}: {exc}")


def _net(root: Path, *args: str) -> subprocess.CompletedProcess:
    """A git call that reaches the remote: never prompts for a credential, bounded in time. The
    only way this module reaches a remote (FR-12's tests count it)."""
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


def _said(result: subprocess.CompletedProcess, fallback: str) -> str:
    return ((result.stderr or "") + (result.stdout or "")).strip()[:1500] or fallback


def _sha(root: Path, ref: str) -> Optional[str]:
    result = _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    sha = (result.stdout or "").strip()
    return sha if result.returncode == 0 and sha else None


def _contains(root: Path, ancestor: str, descendant: str) -> bool:
    return (
        ancestor == descendant
        or _git(root, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0
    )


def _count(root: Path, tip: str, without: str) -> int:
    counted = _git(root, "rev-list", "--count", tip, f"^{without}")
    try:
        return int((counted.stdout or "").strip())
    except ValueError:
        return 0


def _count_all(root: Path, tip: str) -> int:
    counted = _git(root, "rev-list", "--count", tip)
    try:
        return int((counted.stdout or "").strip())
    except ValueError:
        return 0


def _first_parents(root: Path, old: str, new: str) -> List[str]:
    listed = _git(root, "rev-list", "--first-parent", f"--max-count={_NOTED_MAX}", new, f"^{old}")
    return [line.strip() for line in (listed.stdout or "").splitlines() if line.strip()]


def project_remote(root: Path) -> Optional[str]:
    """The project's remote (D5): `origin` when it has one, else its only remote; None where it has
    none, several without an `origin`, or the directory is not a repository."""
    listed = _git(root, "remote")
    if listed.returncode != 0:
        return None
    names = [line.strip() for line in (listed.stdout or "").splitlines() if line.strip()]
    if "origin" in names:
        return "origin"
    return names[0] if len(names) == 1 else None


#: An HTTP 401 or 403 as git reports it ("The requested URL returned error: 403"). Never the bare
#: digits: a `--porcelain` refusal echoes the pushed sha and the remote's path, and either can hold
#: them, which once read a server hook's refusal as credentials and retried it at every timed sync.
_HTTP_DENIED = re.compile(r"(?:error|http(?:/[\d.]+)?|status)[:\s]+40[13]\b")


def classify(said: str) -> str:
    """What a refused push (or a failed fetch) was (D6): `lease`, `protected`, `credentials`,
    `unreachable`, or `rejected` for any other refusal (a server hook), from git's own words."""
    text = (said or "").lower()
    if "stale info" in text or "fetch first" in text or "non-fast-forward" in text:
        return LEASE
    if any(
        marker in text
        for marker in (
            "protected branch",
            "gh006",
            "gh013",
            "rule violation",
            "pull request",
            "required status check",
            "tf402455",
        )
    ):
        return PROTECTED
    if _HTTP_DENIED.search(text) or any(
        marker in text
        for marker in (
            "authentication failed",
            "permission denied",
            "could not read username",
            "could not read password",
            "terminal prompts disabled",
            "invalid username or password",
            "access denied",
        )
    ):
        return CREDENTIALS
    if any(
        marker in text
        for marker in (
            "could not resolve host",
            "unable to access",
            "timed out",
            "timeoutexpired",
            "connection refused",
            "network is unreachable",
            "could not read from remote repository",
            "does not appear to be a git repository",
            "no such file or directory",
            "failed to connect",
            "connection reset",
        )
    ):
        return UNREACHABLE
    return REJECTED


def _checked_out_at(root: Path, branch: str) -> Optional[Path]:
    """The worktree that has *branch* checked out, or None."""
    listed = _git(root, "worktree", "list", "--porcelain")
    path: Optional[str] = None
    for line in (listed.stdout or "").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :].strip()
        elif line.strip() == f"branch refs/heads/{branch}" and path:
            return Path(path)
    return None


def _dirty_checkout(root: Path, branch: str, hub_written: Collection[str]) -> Optional[Path]:
    """The checkout of *branch* when it holds uncommitted changes (the Hub's own document writes
    excepted, F515), else None."""
    from .task_integration import has_uncommitted_changes

    checkout = _checked_out_at(root, branch)
    if checkout is None:
        return None
    same = checkout.resolve() == root.resolve()
    return checkout if has_uncommitted_changes(checkout, hub_written if same else ()) else None


def _dirty_reason(branch: str, checkout: Path, what: str) -> str:
    return (
        f"{branch} is checked out at {checkout} with uncommitted changes, so the Hub cannot {what}: "
        "commit or stash them, and the next sync does it. The Hub never touches a checkout "
        "holding your changes"
    )


def _move_local(
    root: Path, branch: str, old: Optional[str], new: str
) -> Optional[subprocess.CompletedProcess]:
    """Set the local *branch* to *new* (a descendant of *old*); the failed git call, or None."""
    checkout = _checked_out_at(root, branch)
    if checkout is None:
        if old is None:
            moved = _git(root, "update-ref", f"refs/heads/{branch}", new)
        else:
            moved = _git(root, "update-ref", f"refs/heads/{branch}", new, old)
    else:
        moved = _git(checkout, "merge", "--ff-only", "-q", new)
    return None if moved.returncode == 0 else moved


def _push(root: Path, remote: str, branch: str, sha: str, expected: Optional[str]):
    """Push *sha* to the remote's *branch* with a lease naming *expected* (None: the remote has no
    such branch). Never forces past the lease."""
    lease = f"--force-with-lease=refs/heads/{branch}:{expected or ''}"
    return _net(root, "push", "-q", "--porcelain", lease, remote, f"{sha}:refs/heads/{branch}")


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
    if merged.returncode not in (0, 1):
        return None, paths or ["(git merge-tree failed: " + _said(merged, "no output") + ")"]
    return None, paths or ["(unknown path)"]


def _refused(out: SyncState, kind: str, said: str, what: str) -> SyncState:
    out.state = kind
    words = {
        UNREACHABLE: "the remote cannot be reached",
        CREDENTIALS: "the remote refused the credentials",
        PROTECTED: f"the remote's {out.branch} does not accept direct pushes (it is protected)",
        REJECTED: "the remote rejected the push",
    }[kind]
    out.reason = f"could not {what} {out.remote}/{out.branch}: {words}. git said: {said}"
    return out


def sync_once(
    root: Path,
    remote: str,
    branch: str,
    hub_written: Collection[str] = (),
    *,
    fetch: bool = True,
    move: bool = True,
) -> SyncState:
    """One sync of *branch* with *remote* (look, bring in, send out). With *fetch* off it compares
    with the remote's main as last fetched; with *move* off it moves and pushes nothing (a look).
    Blocking: call it inside `blocking.run_serialized`."""
    out = SyncState(branch=branch, remote=remote)
    local_ref, tracking = f"refs/heads/{branch}", f"refs/remotes/{remote}/{branch}"
    for _attempt in range(LEASE_ATTEMPTS):
        out.reason, out.conflicting_files = "", []
        fetched_ok = True
        if fetch:
            fetched = _net(root, "fetch", "-q", remote, f"+{local_ref}:{tracking}")
            if fetched.returncode != 0:
                said = _said(fetched, "git fetch failed")
                if "couldn't find remote ref" in said.lower():
                    # The remote has no main yet: the local one is all there is to send out.
                    _git(root, "update-ref", "-d", tracking)
                else:
                    fetched_ok = False
                    kind = classify(said)
                    kind = kind if kind in (CREDENTIALS,) else UNREACHABLE
                    _refused(out, kind, said, "fetch")
        out.local, out.remote_tip = _sha(root, local_ref), _sha(root, tracking)
        local, tip = out.local, out.remote_tip
        if local is not None and tip is not None:
            out.local_only, out.remote_only = _count(root, local, tip), _count(root, tip, local)
        else:
            out.local_only = _count_all(root, local) if local else 0
            out.remote_only = _count_all(root, tip) if tip else 0
        if not fetched_ok:
            return out
        if local is None and tip is None:
            out.state, out.reason = EQUAL, f"neither the local nor {remote}'s {branch} exists"
            return out
        if local == tip:
            out.state = EQUAL
            return out
        if local is None or (tip is not None and _contains(root, local, tip)):
            # 2 bring in: the remote is ahead and the local main holds nothing it lacks.
            out.state = BEHIND
            dirty = _dirty_checkout(root, branch, hub_written)
            if dirty is not None:
                out.reason = _dirty_reason(branch, dirty, f"bring {remote}'s {branch} in")
                return out
            if not move or tip is None:
                return out
            failed = _move_local(root, branch, local, tip)
            if failed is not None:
                out.reason = f"git could not move {branch}: {_said(failed, 'it refused')}"
                return out
            out.moved_through = _first_parents(root, local, tip) if local else [tip]
            out.local, out.updated, out.state = tip, True, EQUAL
            out.local_only = out.remote_only = 0
            return out
        if tip is None or _contains(root, tip, local):
            # 3 send out: the local main is ahead.
            out.state = AHEAD
            if not move:
                return out
            pushed = _push(root, remote, branch, local, tip)
            if pushed.returncode != 0:
                said = _said(pushed, "git push failed")
                kind = classify(said)
                if kind == LEASE and fetch:
                    continue  # the remote moved since the fetch: look again
                if kind == LEASE:
                    out.reason = f"{remote}'s {branch} moved since it was last fetched"
                    return out
                return _refused(out, kind, said, "push to")
            _git(root, "update-ref", tracking, local)
            out.remote_tip, out.pushed, out.state = local, True, EQUAL
            out.local_only = out.remote_only = 0
            return out
        # Both moved.
        out.state = SPLIT
        if not move:
            out.reason = (
                f"the local {branch} and {remote}'s {branch} have each moved; the next sync merges "
                "them where the merge is clean"
            )
            return out
        tree, conflicts = _merge_tree(root, local, tip)
        if tree is None:
            out.conflicting_files = conflicts
            out.reason = (
                f"the local {branch} has {out.local_only} commit(s) {remote}'s does not, and "
                f"{remote}'s has {out.remote_only} the local one does not, and merging them "
                f"conflicts in {', '.join(conflicts)}: merge {remote}/{branch} into {branch} "
                "yourself"
            )
            return out
        dirty = _dirty_checkout(root, branch, hub_written)
        if dirty is not None:
            out.reason = _dirty_reason(branch, dirty, f"merge {remote}'s {branch} into it")
            return out
        from .worktrees import COMMIT_IDENTITY

        made = _git(
            root,
            "-c",
            f"user.name={COMMIT_IDENTITY[0]}",
            "-c",
            f"user.email={COMMIT_IDENTITY[1]}",
            "commit-tree",
            tree,
            "-p",
            local,
            "-p",
            tip,
            "-m",
            f"Merge {remote}/{branch} into {branch}",
        )
        merge = (made.stdout or "").strip()
        if made.returncode != 0 or not merge:
            out.reason = f"git could not make the merge commit: {_said(made, 'it refused')}"
            return out
        pushed = _push(root, remote, branch, merge, tip)
        if pushed.returncode != 0:
            said = _said(pushed, "git push failed")
            kind = classify(said)
            if kind == LEASE:
                continue
            return _refused(out, kind, said, "push the merge to")
        _git(root, "update-ref", tracking, merge)
        out.remote_tip, out.pushed = merge, True
        failed = _move_local(root, branch, local, merge)
        if failed is not None:
            # The remote holds the merge, which contains the local main: the next sync brings it in.
            out.state, out.remote_only, out.local_only = BEHIND, 1, 0
            out.reason = f"git could not move {branch}: {_said(failed, 'it refused')}"
            return out
        out.moved_through = [merge]
        out.local, out.updated, out.state = merge, True, EQUAL
        out.local_only = out.remote_only = 0
        return out
    out.state = AHEAD if out.state == AHEAD else SPLIT
    out.reason = (
        f"{remote}'s {branch} kept moving during {LEASE_ATTEMPTS} pushes; the next sync tries again"
    )
    return out


# --- the project's sync ---------------------------------------------------------------------------


@dataclass
class _Inputs:
    root: Path
    remote: str
    branch: str
    hub_written: List[str]


async def _inputs(project_id: str) -> Optional[_Inputs]:
    """What one sync of *project_id* needs, or None where there is no sync (FR-12): the setting off,
    no main branch, no directory, or no remote. Reads git's remote list only: no network."""
    from . import blocking, landing_queue, project_workspace
    from .db.engine import async_session_factory
    from .db.models import Project

    async with async_session_factory() as session:
        project = await session.get(Project, project_id)
        if project is None or not project.main_sync or not project.main_branch:
            return None
        branch = project.main_branch
        try:
            root = (await project_workspace.resolve_project_workspace(session, project_id)).root
        except Exception:  # noqa: BLE001 -- no directory, nothing to sync
            return None
        written = sorted(await landing_queue._hub_written(session, project_id))
        await session.commit()
    remote = await blocking.run(project_remote, root)
    if remote is None:
        return None
    return _Inputs(root=root, remote=remote, branch=branch, hub_written=written)


async def enabled(project_id: str) -> bool:
    """Whether *project_id* syncs at all: the setting on, a main branch, and a remote."""
    return await _inputs(project_id) is not None


def _from_row(row: Any) -> SyncState:
    return SyncState(
        branch=row.branch,
        remote=row.remote,
        local=row.local_sha,
        remote_tip=row.remote_sha,
        local_only=int(row.local_only or 0),
        remote_only=int(row.remote_only or 0),
        state=row.state,
        reason=row.reason or "",
        conflicting_files=list(row.conflicting_files or []),
        last_synced_at=row.last_synced_at,
    )


async def _record(project_id: str, state: SyncState, *, synced: bool) -> SyncState:
    """Write *state* as the project's one row (D8), and announce it when its `state`, `local` or
    `remote_tip` changed. A look (*synced* off) keeps the last sync's time, and keeps a verdict
    only a sync can reach (unreachable, a split's conflict) while the tips it was made on stand."""
    from .db.engine import async_session_factory
    from .db.models import MainSyncState

    now = datetime.now(timezone.utc)
    async with async_session_factory() as session:
        row = await session.get(MainSyncState, project_id)
        before = None if row is None else (row.state, row.local_sha, row.remote_sha)
        if row is None:
            row = MainSyncState(project_id=project_id, branch=state.branch, remote=state.remote)
            session.add(row)
        elif not synced:
            same_tips = (row.local_sha, row.remote_sha) == (state.local, state.remote_tip)
            if (
                same_tips
                and row.state in _VERDICTS
                and row.branch == state.branch
                and (row.state != SPLIT or row.conflicting_files)
            ):
                state.state, state.reason = row.state, row.reason or ""
                state.conflicting_files = list(row.conflicting_files or [])
            state.last_synced_at = row.last_synced_at
        if synced:
            state.last_synced_at = now
        row.branch, row.remote = state.branch, state.remote
        row.local_sha, row.remote_sha = state.local, state.remote_tip
        row.local_only, row.remote_only = state.local_only, state.remote_only
        row.state, row.reason = state.state, state.reason or None
        row.conflicting_files = list(state.conflicting_files)
        row.last_synced_at = state.last_synced_at
        row.updated_at = now
        await session.commit()
    if before != (state.state, state.local, state.remote_tip):
        await broadcast(project_id, state)
    return state


async def broadcast(project_id: str, state: SyncState) -> None:
    from .sse import sse_manager

    try:
        await sse_manager.broadcast(project_id, EVENT, state.view())
    except Exception:  # noqa: BLE001
        logger.debug("main sync broadcast failed", exc_info=True)


async def sync(
    project_id: str, why: str = "", *, record_later: bool = False
) -> Optional[SyncState]:
    """One sync of *project_id* (look, bring in, send out), in the serialized git lane (D2), its
    result recorded and announced. None where the project does no sync (FR-12). Never raises.

    With *record_later* the git half is awaited and the row's write runs in the background: a
    caller holding its own open database transaction (a turn about to create its checkout) must
    not wait on a second writer."""
    from . import blocking, main_watch

    try:
        inputs = await _inputs(project_id)
        if inputs is None:
            return None
        state = await blocking.run_serialized(
            sync_once, inputs.root, inputs.remote, inputs.branch, inputs.hub_written
        )
        for sha in state.moved_through:
            main_watch.note_own_merge(sha)
        if state.state not in (EQUAL, BEHIND, AHEAD):
            logger.info(
                "main sync of %s (%s): %s -- %s",
                project_id,
                why or "asked",
                state.state,
                state.reason,
            )
        if record_later:
            job = asyncio.get_running_loop().create_task(_after(project_id, state, inputs.root))
            _pending.add(job)
            job.add_done_callback(_pending.discard)
        else:
            await _after(project_id, state, inputs.root)
        return state
    except Exception:  # noqa: BLE001 -- a sync never breaks what asked for it
        logger.warning("could not sync main in %s (%s)", project_id, why, exc_info=True)
        return None


#: Background writes of a sync's row (`sync(record_later=True)`).
_pending: Set["asyncio.Task[Any]"] = set()


async def _after(project_id: str, state: SyncState, root: Path) -> None:
    from . import landing_queue

    try:
        await _record(project_id, state, synced=True)
        if state.updated:
            await landing_queue._refresh_reachability(project_id, root)
    except Exception:  # noqa: BLE001
        logger.warning("could not record the main sync of %s", project_id, exc_info=True)


async def settle() -> None:
    """Wait for every background write a sync scheduled (tests, and shutdown)."""
    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)


async def current(project_id: str) -> Optional[SyncState]:
    """Where *project_id*'s main stands, with no fetch and no move: a look against the remote's
    main as last fetched, holding the last sync's verdict while its tips stand. None where the
    project does no sync."""
    from . import blocking

    inputs = await _inputs(project_id)
    if inputs is None:
        return None
    state = await blocking.run(
        lambda: sync_once(
            inputs.root, inputs.remote, inputs.branch, inputs.hub_written, fetch=False, move=False
        )
    )
    return await _record(project_id, state, synced=False)


async def sync_now(project_id: str) -> Optional[SyncState]:
    """The operator's Sync now: says `syncing` while it runs, then answers where main stands."""
    from .db.engine import async_session_factory
    from .db.models import MainSyncState

    if not await enabled(project_id):
        return None
    async with async_session_factory() as session:
        row = await session.get(MainSyncState, project_id)
        if row is not None:
            row.state = SYNCING
            await session.commit()
            await broadcast(project_id, _from_row(row))
    return await sync(project_id, "Sync now")


async def before_start(project_id: str) -> Optional[SyncState]:
    """The sync before a new task's checkout or a build's branch is made (FR-6, FR-8, FR-10)."""
    return await sync(project_id, "a task is starting", record_later=True)


async def timed_sync(only: Optional[Collection[str]] = None) -> int:
    """Sync every project whose setting is on (or those in *only*): the main watch's timer (D3).
    Returns how many synced."""
    from sqlalchemy import select

    from .db.engine import async_session_factory
    from .db.models import Project

    async with async_session_factory() as session:
        query = select(Project.id).where(Project.main_sync.is_(True))
        ids = list((await session.execute(query)).scalars().all())
    done = 0
    for project_id in ids:
        if only is not None and project_id not in only:
            continue
        if await sync(project_id, "the timed sync") is not None:
            done += 1
    return done


def apply_setting(
    project: Any, submitted: Dict[str, Any], *, pr_landing_now: bool, main_sync_now: bool
) -> bool:
    """D9, at a settings save: `main_sync` as it should be stored. Naming it marks it the operator's
    choice; turning PR landing on turns it on too, unless the operator set it themselves."""
    if "main_sync" in submitted:
        project.main_sync_set_by_operator = True
        return bool(main_sync_now)
    if pr_landing_now and not project.pr_landing and not project.main_sync_set_by_operator:
        return True
    return bool(main_sync_now)
