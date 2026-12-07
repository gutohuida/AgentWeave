"""Every turn carries a small vault index -- the log of what each run's index showed

Revision ID: 0211
Revises: 0210
Create Date: 2026-12-07 22:30:00.000000

`every-turn-carries-a-small-vault-index` (Tier 2), task `turn-index`. Additive only:
`vault_index_shows`, one row per lesson a run's index showed or left out, or one run-level row
saying it showed nothing or could not be read.

Hazard: this runs on the operator's live database at their next restart. It adds one table and an
index; nothing is backfilled and no existing value changes. Rollback: the downgrade drops the
table, losing only the log.

Guarded for a missing `projects` (an upgrade starting from an early revision reaches this with only
that revision's tables), for the table `create_all` already built, and for it already absent on
downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0211"
down_revision = "0210"
branch_labels = None
depends_on = None

_SHOWS = "vault_index_shows"


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "projects" not in tables or _SHOWS in tables:
        return
    op.create_table(
        _SHOWS,
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("entry_id", sa.String(64), nullable=True),
        sa.Column("position", sa.Integer(), nullable=True),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_vault_index_shows_project_run", _SHOWS, ["project_id", "run_id"])


def downgrade() -> None:
    if _SHOWS in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_table(_SHOWS)
