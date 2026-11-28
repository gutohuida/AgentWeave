"""conversations remember who archived them -- conversations.archived_by

Revision ID: 0195
Revises: 0194
Create Date: 2026-11-28 12:00:00.000000

`screens-stop-repeating-work-on-every-read` (task conversations-archive, FR-11, FR-12, FR-15).
The Hub now archives a conversation it created once it is finished, and reopens one it archived
when input comes back to it; one the operator archived stays archived. `archived_by` is what tells
the two apart: `operator`, `hub`, or NULL (archived before this column, or by a cutover or an
agent's removal, which behave as today).

Runs on the operator's :8000 data at its next restart. Additive, nullable with no default: no row
is changed, so every conversation archived before reads as not the Hub's and is never reopened.
The one-time archive of the backlog is not this migration's: the stall sweep's first pass does it.

Rollback: the downgrade drops the column (plain `DROP COLUMN`, SQLite 3.35+, as `0193` does);
`scripts/unarchive_hub_archived.py` reopens what the Hub archived, and should run first.
Guarded for a database without the table and for the column already present (`create_all`).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0195"
down_revision = "0194"
branch_labels = None
depends_on = None


def _columns() -> set:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("conversations"):
        return set()
    return {column["name"] for column in inspector.get_columns("conversations")}


def upgrade() -> None:
    columns = _columns()
    if columns and "archived_by" not in columns:
        op.add_column("conversations", sa.Column("archived_by", sa.String(16), nullable=True))


def downgrade() -> None:
    if "archived_by" in _columns():
        op.drop_column("conversations", "archived_by")
