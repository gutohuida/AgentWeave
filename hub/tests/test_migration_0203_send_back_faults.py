"""Migration 0203 -- the `send_back_faults` table (`every-send-back-says-whose-fault-it-was`, D1).

0203 runs on the operator's real database at their next restart. These pin that it only adds the
table (no existing table changes, no send-back is labelled by it), that the table it creates takes
the rows the Hub writes, and that the downgrade puts the schema back exactly.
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


def test_0203_adds_only_the_table_labels_nothing_and_round_trips(tmp_path) -> None:
    db_file = tmp_path / "faults.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP TABLE send_back_faults")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0202')")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO task_transitions (id, project_id, task_id, from_status, to_status, "
            "actor_kind, origin, reason_class, reason, created_at) VALUES ('ttr-old', 'proj-old', "
            "'task-old', 'under_review', 'revision_needed', 'run', 'actor', 'defect', 'wrong', "
            "'2026-12-01T00:00:00')"
        )
        conn.commit()
    before = _schema(db_file)

    _upgrade_to(db_url, "0203")

    after = _schema(db_file)
    assert {name for name in after if name not in before} == {
        "send_back_faults",
        "ix_send_back_faults_task_id",
        "ix_send_back_faults_transition_id",
    }
    assert all(after[name] == before[name] for name in before), "an existing table changed"
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT count(*) FROM send_back_faults").fetchone() == (0,)
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0203",)
        conn.execute(
            "INSERT INTO send_back_faults (id, project_id, task_id, transition_id, side, "
            "decided_by, basis, created_at) VALUES ('sbf-1', 'proj-old', 'task-old', 'ttr-old', "
            "'pending', 'rule', 'awaiting the classifier', '2026-12-03T00:00:00')"
        )
        assert conn.execute("SELECT contested FROM send_back_faults").fetchone() == (0,)
        conn.commit()

    _downgrade_to(db_url, "0202")

    assert _schema(db_file) == before
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT reason_class, reason FROM task_transitions").fetchall() == [
            ("defect", "wrong")
        ]


def test_0203_is_a_no_op_over_a_schema_create_all_built(tmp_path) -> None:
    db_file = tmp_path / "built.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0202')")
        conn.commit()
    before = _schema(db_file)
    _upgrade_to(db_url, "0203")
    assert _schema(db_file) == before
