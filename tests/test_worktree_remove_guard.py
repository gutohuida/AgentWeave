"""F1223: a hand-made worktree's junction must not take main's node_modules with it."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / ".claude" / "hooks" / "worktree-remove-guard.py"
SCRIPT = ROOT / "scripts" / "remove_worktree.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load(HOOK, "worktree_remove_guard")


@pytest.mark.parametrize(
    "command",
    [
        "git worktree remove --force ../wt",
        'git -C "$R" worktree remove --force /tmp/qa-base/wt; git worktree prune',
        "cd x && git -c core.longpaths=true worktree  remove C:/tmp/wt",
        "Stop-Process -Id 1; git.exe worktree remove --force C:\\tmp\\wt",
        "out=$(git worktree remove ../wt 2>&1)",
        "& 'C:\\Program Files\\Git\\cmd\\git.exe' worktree remove ../wt",
        "set -e\n  git worktree remove ../wt",
    ],
)
def test_the_guard_refuses_git_worktree_remove(command):
    assert guard.refuses(command)


@pytest.mark.parametrize(
    "command",
    [
        "git worktree add --detach /tmp/wt HEAD",
        "git worktree list | grep remove",
        "git worktree prune",
        "py -3.11 scripts/remove_worktree.py /tmp/wt",
        "rm -rf /tmp/wt",
        "git commit -m 'refuse git worktree remove in a hook'",
        "cat >> notes.md <<'E'\nA hook refuses `git worktree remove` now.\nE",
    ],
)
def test_the_guard_allows_everything_else(command):
    assert not guard.refuses(command)


def _hook(event: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HOOK)], input=json.dumps(event), capture_output=True, text=True
    )


def test_the_hook_blocks_with_exit_2_and_names_the_script():
    blocked = _hook({"tool_name": "Bash", "tool_input": {"command": "git worktree remove x"}})
    assert blocked.returncode == 2
    assert "scripts/remove_worktree.py" in blocked.stderr
    other = _hook({"tool_name": "Read", "tool_input": {"command": "git worktree remove x"}})
    assert other.returncode == 0
    broken = subprocess.run([sys.executable, str(HOOK)], input="{", capture_output=True, text=True)
    assert broken.returncode == 0


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@e.x", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _link_dir(source: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(source), str(link))
    else:
        link.symlink_to(source, target_is_directory=True)


def test_the_script_removes_the_worktree_and_leaves_the_link_target_whole(tmp_path):
    target = tmp_path / "shared" / "node_modules"
    (target / ".bin").mkdir(parents=True)
    (target / ".bin" / "eslint").write_text("x")
    repo = tmp_path / "repo"
    (repo / "ui").mkdir(parents=True)
    (repo / "ui" / "a.txt").write_text("a")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "i")
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree))
    _link_dir(target, worktree / "ui" / "node_modules")

    removed = subprocess.run(
        [sys.executable, str(SCRIPT), str(worktree), "--repo", str(repo)],
        capture_output=True,
        text=True,
    )

    assert removed.returncode == 0, removed.stderr
    assert not worktree.exists()
    assert (target / ".bin" / "eslint").read_text() == "x"
    listed = subprocess.run(
        ["git", "worktree", "list"], cwd=repo, capture_output=True, text=True, check=True
    )
    assert str(worktree.name) not in listed.stdout
