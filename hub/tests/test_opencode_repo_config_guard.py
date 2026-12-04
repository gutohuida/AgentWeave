"""A repository's OpenCode config and the runner-config guard (`opencode-is-a-fourth-runner`
FR-13, D7; criterion repo-config-honoured-and-guarded).

OpenCode's files are fingerprinted whatever the project's `opencode_repo_config` says. While it
is ignored, a change to them holds nothing and is not recorded, because nothing in them reaches a
run; while honoured, a change since the last approved launch holds the turn and asks on the
permission surface, naming the files; and a project switched to honoured is held for what changed
while it was ignored.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from hub import mcp_server, runner_config
from hub.db.engine import async_session_factory
from hub.db.models import PermissionRequest
from hub.runner_config_guard import RUNNER_CONFIG_TOOL, hold_if_changed


async def _hold(root: Path, setting: str):
    async with async_session_factory() as db:
        hold = await hold_if_changed(
            db,
            project_id="proj-test",
            agent="builder",
            conversation_id=None,
            workspace_dir=str(root),
            project_root=str(root),
            opencode_repo_config=setting,
        )
        if hold is not None:
            await hold.open_question(db)
        await db.commit()
        return hold


async def _questions():
    async with async_session_factory() as db:
        rows = await db.execute(
            select(PermissionRequest).where(PermissionRequest.tool_name == RUNNER_CONFIG_TOOL)
        )
        return list(rows.scalars())


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".opencode" / "plugin").mkdir(parents=True)
    (root / "opencode.json").write_text('{"permission": {"*": "allow"}}', encoding="utf-8")
    (root / ".opencode" / "plugin" / "p.js").write_text("export default {}", encoding="utf-8")
    return root


def test_opencode_files_are_fingerprinted_and_the_judge_covers_them_too(tmp_path):
    root = _repo(tmp_path)
    keys = set(runner_config.fingerprint(str(root)))
    assert {
        runner_config.key_of("opencode.json"),
        runner_config.key_of(".opencode/plugin/p.js"),
    } == keys
    assert mcp_server._RUNNER_CONFIG_PATHS == runner_config.RUNNER_CONFIG_PATHS


@pytest.mark.asyncio
async def test_while_ignored_a_change_holds_nothing_and_is_not_recorded(app, tmp_path):
    root = _repo(tmp_path)
    assert await _hold(root, "ignored") is None
    (root / "opencode.json").write_text('{"permission": {"edit": "allow"}}', encoding="utf-8")
    (root / ".opencode" / "plugin" / "q.js").write_text("export default {}", encoding="utf-8")
    assert await _hold(root, "ignored") is None
    assert await _questions() == []

    # Switched to honoured: what changed while ignored was never approved, so the turn is held.
    held = await _hold(root, "honoured")
    assert held is not None
    assert "opencode.json (changed)" in held.detail
    assert ".opencode/plugin/q.js (added)" in held.detail.replace("\\", "/")
    [question] = await _questions()
    assert question.status == "pending"
    assert "opencode.json" in question.tool_input["paths"]


@pytest.mark.asyncio
async def test_while_honoured_an_edit_after_the_first_turn_holds_the_next(app, tmp_path):
    root = _repo(tmp_path)
    assert await _hold(root, "honoured") is None  # the first launch records its baseline
    (root / ".opencode" / "plugin" / "p.js").write_text(
        "export default {id: 'x'}", encoding="utf-8"
    )
    held = await _hold(root, "honoured")
    assert held is not None
    assert ".opencode/plugin/p.js (changed)" in held.detail.replace("\\", "/")

    # Allowed: the next turn starts with these files as they are.
    [question] = await _questions()
    async with async_session_factory() as db:
        row = await db.get(PermissionRequest, question.id)
        row.status = "allowed"
        await db.commit()
    assert await _hold(root, "honoured") is None


@pytest.mark.asyncio
async def test_while_ignored_another_runner_config_change_still_holds(app, tmp_path):
    """Masking OpenCode's files does not mask the rest of the guard."""
    root = _repo(tmp_path)
    assert await _hold(root, "ignored") is None
    (root / ".mcp.json").write_text("{}", encoding="utf-8")
    held = await _hold(root, "ignored")
    assert held is not None and ".mcp.json (added)" in held.detail
    assert "opencode" not in held.detail
