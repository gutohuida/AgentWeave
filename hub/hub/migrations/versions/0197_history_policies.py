"""history stays bounded -- history_policies, projects.history_archive_*, ix_test_history_project_recorded

Revision ID: 0197
Revises: 0196
Create Date: 2026-11-29 00:30:00.000000

`history-stays-bounded` (D1, D4, D8; Tier 2). Creates `history_policies`, one row per project and
kind of history whose NULL fields mean the kind's default (`history_retention.DEFAULTS`), adds the
nullable `projects.history_archive_folder` and `projects.history_archive_previous`, and builds
`ix_test_history_project_recorded` on `test_history (project_id, recorded_at)`.

Each non-NULL `trace_settings.retention_days` is copied into a `traces` row with `action =
'archive'` (FR-2, decided 2026-11-28); every other project reads the defaults. The column itself
stays, unread, until a later migration drops it.

Runs on the operator's :8000 data at its next restart: the index build reads ~1.7 M test results
(H2, accepted 2026-11-28; the acceptance drive times it on a copy).

Rollback: the downgrade drops the index, the two columns and the table. Archive files are never
touched by either direction. Guarded for a database without the tables and for objects already
present (`create_all`).
"""

from __future__ import annotations

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "0197"
down_revision = "0196"
branch_labels = None
depends_on = None

_INDEX = "ix_test_history_project_recorded"
_PROJECT_COLUMNS = ("history_archive_folder", "history_archive_previous")


def _inspector():
    return sa.inspect(op.get_bind())


def upgrade() -> None:
    inspector = _inspector()
    if not inspector.has_table("history_policies"):
        op.create_table(
            "history_policies",
            sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), primary_key=True),
            sa.Column("kind", sa.String(32), primary_key=True),
            sa.Column("window_days", sa.Integer(), nullable=True),
            sa.Column("action", sa.String(16), nullable=True),
            sa.Column("archive_state", sa.String(16), nullable=True),
            sa.Column("archive_stopped_reason", sa.Text(), nullable=True),
            sa.Column("measured_rows", sa.Integer(), nullable=True),
            sa.Column("measured_bytes", sa.Integer(), nullable=True),
            sa.Column("oldest_at", sa.DateTime(), nullable=True),
            sa.Column("measured_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
    if inspector.has_table("projects"):
        columns = {column["name"] for column in inspector.get_columns("projects")}
        for name in _PROJECT_COLUMNS:
            if name not in columns:
                op.add_column("projects", sa.Column(name, sa.Text(), nullable=True))
    if inspector.has_table("test_history"):
        indexes = {index["name"] for index in inspector.get_indexes("test_history")}
        if _INDEX not in indexes:
            op.create_index(_INDEX, "test_history", ["project_id", "recorded_at"])
    if inspector.has_table("trace_settings") and inspector.has_table("projects"):
        trace_columns = {column["name"] for column in inspector.get_columns("trace_settings")}
        if "retention_days" in trace_columns:
            # Only projects that still exist (`history_policies.project_id` references them), and
            # never over a traces row already there: a real startup runs `create_all` first, so
            # the table may exist, empty, before this runs; and a rerun must not double-insert.
            op.get_bind().execute(
                sa.text(
                    "INSERT INTO history_policies (project_id, kind, window_days, action, "
                    "updated_at) "
                    "SELECT t.project_id, 'traces', t.retention_days, 'archive', :now "
                    "FROM trace_settings t JOIN projects p ON p.id = t.project_id "
                    "WHERE t.retention_days IS NOT NULL AND NOT EXISTS ("
                    "SELECT 1 FROM history_policies h "
                    "WHERE h.project_id = t.project_id AND h.kind = 'traces')"
                ).bindparams(sa.bindparam("now", type_=sa.DateTime())),
                {"now": datetime.now(timezone.utc).replace(tzinfo=None)},
            )


def downgrade() -> None:
    inspector = _inspector()
    if inspector.has_table("test_history"):
        indexes = {index["name"] for index in inspector.get_indexes("test_history")}
        if _INDEX in indexes:
            op.drop_index(_INDEX, table_name="test_history")
    if inspector.has_table("projects"):
        columns = {column["name"] for column in inspector.get_columns("projects")}
        for name in _PROJECT_COLUMNS:
            if name in columns:
                op.drop_column("projects", name)
    if inspector.has_table("history_policies"):
        op.drop_table("history_policies")
