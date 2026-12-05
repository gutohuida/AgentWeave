"""Agents propose settings changes the operator edits and applies -- the proposals table

Revision ID: 0207
Revises: 0206
Create Date: 2026-12-04 22:00:00.000000

`agents-propose-settings-changes-the-operator-edits-and-applies` (Tier 2), task
`store-and-agent-tools`, D1. One additive change: `settings_proposals`, one row per proposal, its
entries a JSON list `[{setting, value_at_proposal, proposed_value, purpose}]` because they are never
queried alone and Apply replaces the set at once.

Hazard: this runs on the operator's live database at their next restart. It only adds a table.
Rollback: the downgrade drops it, losing proposals and never a setting.

Guarded for a missing `projects` (an upgrade starting from an early revision reaches this with only
that revision's tables) and for a table `create_all` already built.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0207"
down_revision = "0206"
branch_labels = None
depends_on = None

_TABLE = "settings_proposals"


def _tables(conn) -> set:
    return set(sa.inspect(conn).get_table_names())


def upgrade() -> None:
    tables = _tables(op.get_bind())
    if "projects" not in tables or _TABLE in tables:
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(64), primary_key=True, nullable=False),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("from_agent", sa.String(64), nullable=True),
        sa.Column("run_id", sa.String(64), nullable=True),
        sa.Column("conversation_id", sa.String(64), nullable=True),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("entries", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("applied_entries", sa.JSON(), nullable=True),
        sa.Column("decided_by", sa.String(64), nullable=True),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_settings_proposals_project_status", _TABLE, ["project_id", "status"])
    op.create_index("ix_settings_proposals_conversation_id", _TABLE, ["conversation_id"])


def downgrade() -> None:
    if _TABLE not in _tables(op.get_bind()):
        return
    op.drop_index("ix_settings_proposals_conversation_id", table_name=_TABLE)
    op.drop_index("ix_settings_proposals_project_status", table_name=_TABLE)
    op.drop_table(_TABLE)
