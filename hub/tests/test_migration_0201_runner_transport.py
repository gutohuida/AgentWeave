"""Migration 0201 -- runners.transport (`copilot-runs-through-its-sdk-with-a-context-window-you-
choose` D1).

0201 runs on the operator's real database at their next restart. These pin that it adds one
nullable column, leaves every existing runner NULL (read as `acp`, so it keeps running over ACP),
changes no other table, and that the downgrade puts the schema back exactly.
"""

from __future__ import annotations

import sqlite3

from tests.test_migrations import _create_all_at, _downgrade_to, _run, _upgrade_to


def _schema(db_file) -> dict:
    with sqlite3.connect(db_file) as conn:
        return {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index') "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }


def test_0201_adds_transport_leaves_existing_runners_null_and_round_trips(tmp_path) -> None:
    db_file = tmp_path / "runners.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE runners DROP COLUMN transport")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0200')")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO runners (id, project_id, name, cli, created_at, updated_at) VALUES "
            "('runner-old', 'proj-old', 'old copilot', 'copilot', '2026-11-30T00:00:00', "
            "'2026-11-30T00:00:00')"
        )
        conn.commit()
    before = _schema(db_file)

    _upgrade_to(db_url, "0201")

    after = _schema(db_file)
    assert set(after) == set(before)
    assert [name for name in before if before[name] != after[name]] == ["runners"]
    with sqlite3.connect(db_file) as conn:
        kept = conn.execute("SELECT id, cli, transport FROM runners").fetchall()
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    assert version == ("0201",)
    assert kept == [("runner-old", "copilot", None)]

    _downgrade_to(db_url, "0200")

    assert _schema(db_file) == before
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT id FROM runners").fetchall() == [("runner-old",)]


def test_0201_is_a_no_op_over_a_schema_create_all_built(tmp_path) -> None:
    db_file = tmp_path / "built.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0200')")
        conn.commit()
    before = _schema(db_file)
    _upgrade_to(db_url, "0201")
    assert _schema(db_file) == before
