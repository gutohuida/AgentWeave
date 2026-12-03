"""Remove a git worktree without deleting what its links point at (F1223).

    py -3.11 scripts/remove_worktree.py <path> [<path> ...] [--repo <dir>]

Git for Windows deletes through a directory junction inside a worktree it removes, so a checkout
with `hub/ui/node_modules` junctioned to the main checkout's empties main's. This unlinks every
symbolic link and junction under each path first, following none of them, then runs
`git worktree remove --force` and `git worktree prune`. A link that cannot be unlinked stops that
path's removal: leaving the checkout is the safe outcome. Stdlib only; mirrors
`hub.worktrees.remove_links_in`, which the Hub's own removals use.

`.claude/hooks/worktree-remove-guard.py` refuses a bare `git worktree remove` and points here.
"""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

#: Windows reparse tags that name a directory link: a symbolic link and a junction (mount point).
_LINK_REPARSE_TAGS = frozenset({0xA000000C, 0xA0000003})


def _is_link(path: str) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)


def remove_links_in(root: Path) -> List[str]:
    """Unlink every link under *root* (or *root* itself, if it is one). Returns those that stuck."""
    stuck: List[str] = []
    if _is_link(os.fspath(root)):
        try:
            _unlink(os.fspath(root))
        except OSError:
            stuck.append(os.fspath(root))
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
            if _is_link(entry.path):
                try:
                    _unlink(entry.path)
                except OSError:
                    stuck.append(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                pending.append(entry.path)
    return stuck


def _git(repo: Optional[str], *args: str) -> subprocess.CompletedProcess:
    command = ["git", *(["-C", repo] if repo else []), *args]
    return subprocess.run(command, capture_output=True, text=True)


def remove(path: Path, repo: Optional[str]) -> bool:
    if path.exists() or os.path.lexists(path):
        stuck = remove_links_in(path)
        if stuck:
            print(f"not removing {path}: could not unlink {stuck[0]}", file=sys.stderr)
            return False
    result = _git(repo, "worktree", "remove", "--force", "--force", str(path))
    if path.exists():
        # git may stop partway (a locked file, or a path it no longer knows); the links are gone
        # again before anything else deletes, since one can appear while git works.
        if remove_links_in(path):
            print(f"not deleting {path}: a link inside it could not be unlinked", file=sys.stderr)
            return False
        shutil.rmtree(path, ignore_errors=True)
    _git(repo, "worktree", "prune")
    if path.exists():
        print(f"{path} is still there: {result.stderr.strip()}", file=sys.stderr)
        return False
    print(f"removed {path}")
    return True


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--repo", help="a checkout of the repository the worktrees belong to")
    parser.add_argument("--force", "-f", action="store_true", help="accepted; always forced")
    args = parser.parse_args(argv)
    ok = all([remove(path, args.repo) for path in args.paths])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
