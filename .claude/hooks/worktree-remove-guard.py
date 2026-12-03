"""PreToolUse guard: refuse `git worktree remove` typed into a shell; point at the safe script.

Git for Windows (2.49) deletes *through* a directory junction inside the worktree it removes. An
agent's hand-made checkout with `hub/ui/node_modules` junctioned to the main checkout's therefore
empties main's: alphabetically, until the first locked file (`@esbuild/.../esbuild.exe`), so
`.bin` always goes and every `hub-ui` check then fails with "'eslint' is not recognized" (F1223,
about 80 task check runs since 2026-11-12). The usual "unlink first" step, `cmd //c rmdir` from
Git Bash, silently does nothing. `rm -rf`, `Remove-Item -Recurse`, `rmdir /s`, `shutil.rmtree` and
`git clean` were measured not to follow a junction here (2026-12-03), so only this one command is
refused. Any failure inside the guard allows the command.
"""

from __future__ import annotations

import json
import re
import sys

# `git` where a command starts (line start, or after `;`, `&`, `|`, `(`, `$(`), possibly by a path,
# then only git's own options (`-C <dir>`, `-c <k=v>`, `--flag`), then `worktree remove`. Prose that
# merely mentions the command -- a commit message, a heredoc, a note -- is not refused.
_ARG = r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s;&|]+)"
_WORKTREE_REMOVE = re.compile(
    r"(?:^|[;&|(\n]|\$\()\s*"
    r"(?:\"[^\"\n]*[\\/]|'[^'\n]*[\\/]|[^\s;&|]*[\\/])?git(?:\.exe)?[\"']?"
    rf"(?:\s+(?:-[Cc]\s+{_ARG}|--?[\w-]+(?:={_ARG})?))*"
    r"\s+worktree\s+remove\b",
    re.IGNORECASE,
)

MESSAGE = (
    "worktree-remove-guard: `git worktree remove` is refused in this repository. On Windows it "
    "deletes through any junction inside the checkout, and a junctioned `node_modules` takes the "
    "main checkout's `hub/ui/node_modules/.bin` with it (F1223). Run instead:\n"
    "  py -3.11 scripts/remove_worktree.py <path> [<path> ...]\n"
    "It unlinks every junction and symlink inside the checkout without following it, then removes "
    "the worktree and prunes. Add `--repo <dir>` when your shell is not inside this repository.\n"
)


def refuses(command: str) -> bool:
    return bool(_WORKTREE_REMOVE.search(command or ""))


def main() -> int:
    try:
        event = json.loads(sys.stdin.read() or "{}")
        if event.get("tool_name") not in ("Bash", "PowerShell"):
            return 0
        command = (event.get("tool_input") or {}).get("command") or ""
    except Exception:  # noqa: BLE001 - never break the session over the guard
        return 0
    if not refuses(command):
        return 0
    sys.stderr.write(MESSAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main())
