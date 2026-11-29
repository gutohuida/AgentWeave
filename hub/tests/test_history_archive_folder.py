"""Archive folder choice and deletion leaving the archive (`history-stays-bounded`, FR-9, FR-10)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hub import history_retention
from hub.db.engine import async_session_factory
from hub.db.models import Project

from .conftest import TEST_PROJECT_ID
from .test_history_retention import _archive, _live, _output, _policy, _seed

PROJECT = TEST_PROJECT_ID
BASE = f"/api/v1/projects/{PROJECT}/history"


async def test_folder_default_refuse_change(app, auth_headers, tmp_path) -> None:
    before = (await app.get(f"{BASE}/settings", headers=auth_headers)).json()["archive"]
    assert before["folder_default"] is True

    blocked = tmp_path / "blocked"
    blocked.write_text("a file, so no folder can be made beneath it")
    refused = await app.put(
        f"{BASE}/archive", json={"folder": str(blocked / "inside")}, headers=auth_headers
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "archive_folder_unwritable"
    unchanged = (await app.get(f"{BASE}/settings", headers=auth_headers)).json()["archive"]
    assert unchanged == before

    # a first pass into the default archive, so there is a previous file to leave alone
    await _policy("agent_output", 1, "archive")
    old = datetime.now(timezone.utc) - timedelta(days=3)
    await _seed(*(_output(f"out-first-{i}", old) for i in range(3)))
    await history_retention.sweep()
    first_path = (await app.get(f"{BASE}/settings", headers=auth_headers)).json()["archive"]["path"]
    first_bytes = Path(first_path).read_bytes()

    target = tmp_path / "new" / "deeper"
    chosen = await app.put(f"{BASE}/archive", json={"folder": str(target)}, headers=auth_headers)
    assert chosen.status_code == 200, chosen.text
    body = chosen.json()
    assert first_path in body["warning"]
    assert body["archive"]["previous_path"] == first_path
    assert body["archive"]["folder"] == str(target)
    assert target.is_dir() and not list(target.iterdir())  # the probe left nothing behind

    await _seed(*(_output(f"out-second-{i}", old) for i in range(2)))
    await history_retention.sweep()
    shown = (await app.get(f"{BASE}/settings", headers=auth_headers)).json()["archive"]
    assert shown["path"] == str(target / f"{PROJECT}.history.db")
    assert shown["exists"] and shown["size_mb"] is not None
    assert shown["previous_path"] == first_path
    connection = _archive(target)
    try:
        ids = {r[0] for r in connection.execute("SELECT id FROM agent_outputs")}
    finally:
        connection.close()
    assert ids == {"out-second-0", "out-second-1"}
    assert Path(first_path).read_bytes() == first_bytes
    assert await _live("agent_outputs", "id") == set()


async def test_folder_not_visible_outside_the_workspace_root(
    app, auth_headers, tmp_path, monkeypatch
) -> None:
    from hub.config import settings

    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(settings, "aw_workspace_root", str(root))
    outside = await app.put(
        f"{BASE}/archive", json={"folder": str(tmp_path / "elsewhere")}, headers=auth_headers
    )
    assert outside.status_code == 422
    assert outside.json()["detail"]["code"] == "archive_folder_not_visible"
    inside = await app.put(
        f"{BASE}/archive", json={"folder": str(root / "arch")}, headers=auth_headers
    )
    assert inside.status_code == 200, inside.text


async def test_project_deletion_leaves_the_archive(app, auth_headers, tmp_path) -> None:
    folder = tmp_path / "kept"
    put = await app.put(f"{BASE}/archive", json={"folder": str(folder)}, headers=auth_headers)
    assert put.status_code == 200, put.text
    await _policy("agent_output", 1, "archive")
    old = datetime.now(timezone.utc) - timedelta(days=3)
    await _seed(*(_output(f"out-keep-{i}", old) for i in range(4)))
    await history_retention.sweep()
    path = folder / f"{PROJECT}.history.db"
    assert path.stat().st_size > 0
    before = path.read_bytes()
    named = (await app.get(f"{BASE}/settings", headers=auth_headers)).json()["archive"]
    assert named["path"] == str(path) and named["exists"] is True

    deleted = await app.delete(f"/api/v1/projects/{PROJECT}", headers=auth_headers)
    assert deleted.status_code in (200, 204), deleted.text
    async with async_session_factory() as db:
        assert await db.get(Project, PROJECT) is None
    assert path.read_bytes() == before
    connection = sqlite3.connect(str(path))
    try:
        assert connection.execute("SELECT count(*) FROM agent_outputs").fetchone()[0] == 4
    finally:
        connection.close()
