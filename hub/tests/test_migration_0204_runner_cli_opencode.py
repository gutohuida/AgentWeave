"""Migration 0204 -- `ck_runners_cli` admits `opencode`, and projects gain `opencode_repo_config`
(`opencode-is-a-fourth-runner`, Contract; FR-1, FR-13).

0204 runs on the operator's real database at their next restart. These pin that it only widens the
constraint and adds a defaulted column, that every existing project reads `ignored`, that the
downgrade refuses while an `opencode` runner exists rather than deleting it, and that a database
`create_all` built is left exactly as it was.
"""

from __future__ import annotations

import sqlite3

import pytest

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


def _insert_runner(conn: sqlite3.Connection, runner_id: str, cli: str) -> None:
    conn.execute(
        "INSERT INTO runners (id, project_id, name, cli, created_at, updated_at) "
        "VALUES (?, 'proj-1', ?, ?, '2026-12-03T00:00:00Z', '2026-12-03T00:00:00Z')",
        (runner_id, runner_id, cli),
    )


def _columns(db_file, table: str) -> set:
    with sqlite3.connect(db_file) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_0204_admits_opencode_defaults_the_setting_and_downgrade_refuses_an_opencode_row(
    tmp_path,
) -> None:
    db_file = tmp_path / "opencode.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0204')")
        conn.commit()
    _downgrade_to(db_url, "0203")
    before = _schema(db_file)
    assert "opencode_repo_config" not in _columns(db_file, "projects")
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('proj-1', 'p', "
            "'2026-12-03T00:00:00Z')"
        )
        _insert_runner(conn, "r-claude", "claude")
        _insert_runner(conn, "r-copilot", "copilot")
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="ck_runners_cli"):
            _insert_runner(conn, "r-opencode", "opencode")

    _upgrade_to(db_url, "0204")

    with sqlite3.connect(db_file) as conn:
        # Every existing project reads the default the operator chose (FR-13).
        assert conn.execute("SELECT id, opencode_repo_config FROM projects").fetchall() == [
            ("proj-1", "ignored")
        ]
        conn.execute("UPDATE projects SET opencode_repo_config = 'honoured'")
        with pytest.raises(sqlite3.IntegrityError, match="ck_projects_opencode_repo_config"):
            conn.execute("UPDATE projects SET opencode_repo_config = 'always'")
        _insert_runner(conn, "r-opencode", "opencode")
        conn.commit()
        assert {row[0] for row in conn.execute("SELECT id FROM runners")} == {
            "r-claude",
            "r-copilot",
            "r-opencode",
        }
        with pytest.raises(sqlite3.IntegrityError, match="ck_runners_cli"):
            _insert_runner(conn, "r-kimi", "kimi")

    with pytest.raises(RuntimeError, match=r"1 runner\(s\) use the opencode CLI"):
        _downgrade_to(db_url, "0203")
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0204",)
        assert conn.execute("SELECT COUNT(*) FROM runners WHERE cli = 'opencode'").fetchone() == (
            1,
        )
        conn.execute("DELETE FROM runners WHERE cli = 'opencode'")
        conn.commit()

    _downgrade_to(db_url, "0203")

    assert _schema(db_file) == before
    with sqlite3.connect(db_file) as conn:
        assert {row[0] for row in conn.execute("SELECT id FROM runners")} == {
            "r-claude",
            "r-copilot",
        }
        with pytest.raises(sqlite3.IntegrityError, match="ck_runners_cli"):
            _insert_runner(conn, "r-opencode", "opencode")


def test_0204_is_a_no_op_over_a_schema_create_all_built(tmp_path) -> None:
    db_file = tmp_path / "built.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0203')")
        conn.commit()
    before = _schema(db_file)
    _upgrade_to(db_url, "0204")
    assert _schema(db_file) == before


def test_0204_is_guarded_when_runners_and_projects_do_not_exist(tmp_path) -> None:
    db_file = tmp_path / "empty.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0203')")
        conn.commit()
    _upgrade_to(db_url, "0204")
    _downgrade_to(db_url, "0203")
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0203",)
