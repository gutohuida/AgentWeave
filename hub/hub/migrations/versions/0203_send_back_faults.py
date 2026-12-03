"""every send-back says whose fault it was -- the send_back_faults table

Revision ID: 0203
Revises: 0202
Create Date: 2026-12-03 21:00:00.000000

`every-send-back-says-whose-fault-it-was` (Tier 2), task `side-recorded`, D1. Creates
`send_back_faults`: one append-only row per decision about a send-back's fault side (work, spec,
harness, merge, paperwork, or pending), who decided it, whether it is a builder's contest, and the
line it rests on. Nothing existing changes and nothing is backfilled here: the send-backs already
recorded stay without a side until the classifier's backfill labels them.

Runs on the operator's :8000 data at its next restart; it only adds the table.

Rollback: the downgrade drops the table, losing only labels. Guarded for a table already present
(`create_all`) or already absent on downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0203"
down_revision = "0202"
branch_labels = None
depends_on = None

_TABLE = "send_back_faults"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("sequence", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("id", sa.String(64), nullable=False, unique=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("task_id", sa.String(64), sa.ForeignKey("tasks.id"), nullable=False),
        sa.Column("transition_id", sa.String(64), nullable=False),
        sa.Column("side", sa.String(16), nullable=False),
        sa.Column("decided_by", sa.String(16), nullable=False),
        sa.Column("contested", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("basis", sa.Text(), nullable=False),
        sa.Column("actor_agent", sa.String(64), nullable=True),
        sa.Column("run_id", sa.String(64), nullable=True),
        sa.Column("job_firing_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_send_back_faults_task_id", _TABLE, ["task_id"])
    op.create_index("ix_send_back_faults_transition_id", _TABLE, ["transition_id"])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_TABLE):
        return
    indexes = {index["name"] for index in inspector.get_indexes(_TABLE)}
    for name in ("ix_send_back_faults_transition_id", "ix_send_back_faults_task_id"):
        if name in indexes:
            op.drop_index(name, table_name=_TABLE)
    op.drop_table(_TABLE)
