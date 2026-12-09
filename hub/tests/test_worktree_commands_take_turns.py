"""`git worktree` commands that change `.git/worktrees/` take turns per repository
(`worktrees.worktree_admin`).

On CI (2026-12-06) a check run's `git worktree add` failed with `could not create directory of
'.git/worktrees/task-2'`: another check run's `git worktree prune` deleted the directory under it.
Driven against real git, eight threads checking out and removing a scratch worktree forty times
each failed 0-3 times a run with `failed to read .git/worktrees/<name>/commondir`, and with the lock
none failed in three runs. That race is too rare to assert on, so these pin what prevents it: no two
such commands on one repository overlap, whichever of the Hub's two git runners issues them.
"""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

from hub import project_checks, traces, worktrees


class _Overlap:
    """Stands in for `traces.run`: each call sleeps briefly and the most calls seen inside at once
    is counted, per kind of command."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.inside = {"admin": 0, "other": 0}
        self.most = {"admin": 0, "other": 0}

    def __call__(self, args, **kwargs):
        git_args = [a for a in args if a != "git"]
        while git_args and git_args[0] == "-c":
            git_args = git_args[2:]
        kind = "admin" if git_args[:1] == ["worktree"] else "other"
        with self._lock:
            self.inside[kind] += 1
            self.most[kind] = max(self.most[kind], self.inside[kind])
        time.sleep(0.05)
        with self._lock:
            self.inside[kind] -= 1
        return subprocess.CompletedProcess(args, 0, "", "")


def _all_at_once(calls) -> None:
    start = threading.Barrier(len(calls))

    def go(call):
        start.wait()
        call()

    threads = [threading.Thread(target=go, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def test_an_add_and_a_prune_from_either_runner_never_overlap(monkeypatch, tmp_path: Path):
    overlap = _Overlap()
    monkeypatch.setattr(traces, "run", overlap)
    root = tmp_path
    _all_at_once(
        [
            lambda: project_checks._git(
                root, "worktree", "add", "--detach", str(root / "a"), "HEAD"
            ),
            lambda: project_checks._git(root, "worktree", "prune"),
            lambda: worktrees._run_git(root, "worktree", "add", str(root / "b"), "main"),
            lambda: worktrees._run_git(root, "worktree", "remove", "--force", str(root / "c")),
            lambda: worktrees._run_git(root, "worktree", "prune", check=False),
            lambda: project_checks._git(
                root, "worktree", "add", "--detach", str(root / "d"), "HEAD"
            ),
        ]
    )
    assert overlap.most["admin"] == 1


def test_other_git_commands_and_other_repositories_do_not_wait(monkeypatch, tmp_path: Path):
    overlap = _Overlap()
    monkeypatch.setattr(traces, "run", overlap)
    _all_at_once(
        [lambda: worktrees._run_git(tmp_path, "status") for _ in range(4)]
        + [lambda: project_checks._git(tmp_path, "worktree", "list", "--porcelain")]
    )
    assert overlap.most["other"] >= 2

    overlap = _Overlap()
    monkeypatch.setattr(traces, "run", overlap)
    _all_at_once(
        [
            lambda: project_checks._git(tmp_path / "one", "worktree", "prune"),
            lambda: project_checks._git(tmp_path / "two", "worktree", "prune"),
        ]
    )
    assert overlap.most["admin"] == 2
