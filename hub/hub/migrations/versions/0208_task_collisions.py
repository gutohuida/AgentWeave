"""Parallel tasks see what their siblings changed -- declared files and the collision record

Revision ID: 0208
Revises: 0207
Create Date: 2026-12-06 15:00:00.000000

`parallel-tasks-see-what-their-siblings-changed` (Tier 2), task `declared-files-and-record`, D1.
Two additive changes:

- `tasks.declared_files`: the paths the spec task a task was created from declared, a JSON list,
  NOT NULL, default `[]`. Every existing row reads `[]`, which means unknown, so no row changes
  meaning.
- `task_collisions`: one append-only row per thing the Hub detected or did about two tasks changing
  the same files (overlap, conflict, predicted overlap, refused hand-in, merge brought in, deferral,
  note delivered).

Hazard: this runs on the operator's live database at their next restart. It only adds a column and
a table. Rollback: the downgrade drops both, losing only the record and the copied paths (the spec
documents still hold the paths).

Guarded for a missing `projects`/`tasks` (an upgrade starting from an early revision reaches this
with only that revision's tables), for a column or table `create_all` already built, and for either
already absent on downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0208"
down_revision = "0207"
branch_labels = None
depends_on = None

_TABLE = "task_collisions"
_INDEXES = ("ix_task_collisions_task_id", "ix_task_collisions_project_created")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "tasks" in tables:
        columns = {c["name"] for c in inspector.get_columns("tasks")}
        if "declared_files" not in columns:
            op.add_column(
                "tasks",
                sa.Column("declared_files", sa.JSON(), nullable=False, server_default="[]"),
            )
    if "projects" not in tables or _TABLE in tables:
        return
    op.create_table(
        _TABLE,
        sa.Column("sequence", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("id", sa.String(64), nullable=False, unique=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("other_task_id", sa.String(64), nullable=True),
        sa.Column("paths", sa.JSON(), nullable=False),
        sa.Column("target", sa.String(256), nullable=True),
        sa.Column("commit_sha", sa.String(64), nullable=True),
        sa.Column("run_id", sa.String(64), nullable=True),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_task_collisions_task_id", _TABLE, ["task_id"])
    op.create_index("ix_task_collisions_project_created", _TABLE, ["project_id", "created_at"])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if _TABLE in tables:
        indexes = {index["name"] for index in inspector.get_indexes(_TABLE)}
        for name in _INDEXES:
            if name in indexes:
                op.drop_index(name, table_name=_TABLE)
        op.drop_table(_TABLE)
    if "tasks" in tables:
        columns = {c["name"] for c in inspector.get_columns("tasks")}
        if "declared_files" in columns:
            op.execute(sa.text("ALTER TABLE tasks DROP COLUMN declared_files"))
