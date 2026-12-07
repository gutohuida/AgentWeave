"""Each task's briefing carries the few items that matter -- the push log and its uses

Revision ID: 0209
Revises: 0208
Create Date: 2026-12-07 02:00:00.000000

`each-task-s-briefing-carries-the-few-items-that-matter` (Tier 2), task `pack-selection-and-log`,
D2, D3, D5. Two additive tables:

- `context_pushes`: one append-only row per decision about a lesson for a briefing (pushed,
  skipped with its reason) and one per briefing that carried none, saying why.
- `context_push_uses`: one append-only row per run naming a lesson it was pushed, and where.

Hazard: this runs on the operator's live database at their next restart. It only adds two tables;
no existing table changes and nothing is backfilled. Rollback: the downgrade drops both, losing only
the log; the briefing composers fail open when the tables are absent (FR-11).

Guarded for a missing `projects` (an upgrade starting from an early revision reaches this with only
that revision's tables), for a table `create_all` already built, and for either already absent on
downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0209"
down_revision = "0208"
branch_labels = None
depends_on = None

_PUSHES = "context_pushes"
_USES = "context_push_uses"
_INDEXES = {
    _PUSHES: (
        ("ix_context_pushes_entry_id", ["entry_id"]),
        ("ix_context_pushes_task_id", ["task_id"]),
        ("ix_context_pushes_project_created", ["project_id", "created_at"]),
    ),
    _USES: (
        ("ix_context_push_uses_push_id", ["push_id"]),
        ("ix_context_push_uses_run_id", ["run_id"]),
    ),
}


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "projects" not in tables:
        return
    if _PUSHES not in tables:
        op.create_table(
            _PUSHES,
            sa.Column("sequence", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("id", sa.String(64), nullable=False, unique=True),
            sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
            sa.Column("entry_id", sa.String(64), nullable=True),
            sa.Column("run_id", sa.String(64), nullable=True),
            sa.Column("task_id", sa.String(64), nullable=False),
            sa.Column("role", sa.String(16), nullable=False),
            sa.Column("lesson_id", sa.String(64), nullable=True),
            sa.Column("outcome", sa.String(16), nullable=False),
            sa.Column("rank", sa.Integer(), nullable=True),
            sa.Column("matched", sa.JSON(), nullable=False),
            sa.Column("matched_value", sa.Text(), nullable=True),
            sa.Column("shown_again", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        for name, columns in _INDEXES[_PUSHES]:
            op.create_index(name, _PUSHES, columns)
    if _USES not in tables:
        op.create_table(
            _USES,
            sa.Column("sequence", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("id", sa.String(64), nullable=False, unique=True),
            sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
            sa.Column("push_id", sa.String(64), nullable=False),
            sa.Column("run_id", sa.String(64), nullable=False),
            sa.Column("kind", sa.String(16), nullable=False),
            sa.Column("where", sa.String(32), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        for name, columns in _INDEXES[_USES]:
            op.create_index(name, _USES, columns)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    for table in (_USES, _PUSHES):
        if table not in tables:
            continue
        indexes = {index["name"] for index in inspector.get_indexes(table)}
        for name, _columns in _INDEXES[table]:
            if name in indexes:
                op.drop_index(name, table_name=table)
        op.drop_table(table)
