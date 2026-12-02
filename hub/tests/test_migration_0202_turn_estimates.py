"""Migration 0202 -- turn_usage and worker_invocations gain `estimated_usd_micros`, `price_ref`
and `billing` (`spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate`, D1/D3).

0202 runs on the operator's real database at their next restart. These pin that it only adds
nullable columns to those two tables, that a Codex turn recorded before it stays unpriced after it
(FR-6, criterion old-turns-stay-unpriced), and that the downgrade puts the schema back exactly.
"""

from __future__ import annotations

import sqlite3

from tests.test_migrations import _create_all_at, _downgrade_to, _run, _upgrade_to

_NEW = ("estimated_usd_micros", "price_ref", "billing")


def _schema(db_file) -> dict:
    with sqlite3.connect(db_file) as conn:
        return {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index') "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }


def test_0202_adds_the_columns_leaves_pre_change_codex_turns_unpriced_and_round_trips(
    tmp_path,
) -> None:
    db_file = tmp_path / "usage.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        for table in ("turn_usage", "worker_invocations"):
            for column in _NEW:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0201')")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO turn_usage (id, run_id, project_id, agent, status, runner, model, "
            "input_tokens, output_tokens, total_tokens, cache_read_tokens, observed_at) VALUES "
            "('usage-old', 'run-old', 'proj-old', 'Dev', 'measured', 'codex', 'gpt-6.1-sol', "
            "1500000, 300000, 1800000, 1200000, '2026-12-01T00:00:00')"
        )
        conn.execute(
            "INSERT INTO worker_invocations (id, project_id, kind, prompt_version, cli, model, "
            "outcome, ai_nano_aiu, created_at) VALUES ('wrk-old', 'proj-old', 'probe', 'v1', "
            "'copilot', NULL, 'ok', 1000000000, '2026-12-01T00:00:00')"
        )
        conn.commit()
    before = _schema(db_file)

    _upgrade_to(db_url, "0202")

    after = _schema(db_file)
    assert set(after) == set(before)
    assert sorted(name for name in before if before[name] != after[name]) == [
        "turn_usage",
        "worker_invocations",
    ]
    with sqlite3.connect(db_file) as conn:
        turn = conn.execute(
            "SELECT id, total_tokens, estimated_usd_micros, price_ref, billing FROM turn_usage"
        ).fetchall()
        call = conn.execute(
            "SELECT id, ai_nano_aiu, estimated_usd_micros, price_ref, billing "
            "FROM worker_invocations"
        ).fetchall()
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    assert version == ("0202",)
    assert turn == [("usage-old", 1800000, None, None, None)]
    assert call == [("wrk-old", 1000000000, None, None, None)]

    _downgrade_to(db_url, "0201")

    assert _schema(db_file) == before
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT id FROM turn_usage").fetchall() == [("usage-old",)]


def test_0202_is_a_no_op_over_a_schema_create_all_built(tmp_path) -> None:
    db_file = tmp_path / "built.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0201')")
        conn.commit()
    before = _schema(db_file)
    _upgrade_to(db_url, "0202")
    assert _schema(db_file) == before
