"""Every turn carries a small vault index -- its size, the operator's pins and kept-out lessons

Revision ID: 0210
Revises: 0209
Create Date: 2026-12-07 21:30:00.000000

`every-turn-carries-a-small-vault-index` (Tier 2), task `pins-and-size`. Additive only:

- `vault_settings.index_size`: `small`, `medium` or `large`, `medium` for every existing row (its
  server default), so a project that never chose keeps the default.
- `vault_index_pins`: one row per promoted lesson the operator pinned, with its pin order.
- `vault_index_holds`: one row per promoted lesson the operator keeps out of the index.

Hazard: this runs on the operator's live database at their next restart. It adds one column with a
server default and two tables; nothing is backfilled and no existing value changes. Rollback: the
downgrade drops both tables and the column, losing only the size choice, the pins and the holds.

Guarded for a missing `projects` or `vault_settings` (an upgrade starting from an early revision
reaches this with only that revision's tables), for a table or column `create_all` already built,
and for either already absent on downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0210"
down_revision = "0209"
branch_labels = None
depends_on = None

_SETTINGS = "vault_settings"
_PINS = "vault_index_pins"
_HOLDS = "vault_index_holds"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if _SETTINGS in tables:
        columns = {column["name"] for column in inspector.get_columns(_SETTINGS)}
        if "index_size" not in columns:
            op.add_column(
                _SETTINGS,
                sa.Column("index_size", sa.String(16), nullable=False, server_default="medium"),
            )
    if "projects" not in tables:
        return
    if _PINS not in tables:
        op.create_table(
            _PINS,
            sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
            sa.Column("entry_id", sa.String(64), nullable=False),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("pinned_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("project_id", "entry_id", name="pk_vault_index_pins"),
        )
    if _HOLDS not in tables:
        op.create_table(
            _HOLDS,
            sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
            sa.Column("entry_id", sa.String(64), nullable=False),
            sa.Column("held_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("project_id", "entry_id", name="pk_vault_index_holds"),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    for table in (_HOLDS, _PINS):
        if table in tables:
            op.drop_table(table)
    if _SETTINGS in tables:
        columns = {column["name"] for column in inspector.get_columns(_SETTINGS)}
        if "index_size" in columns:
            with op.batch_alter_table(_SETTINGS) as batch:
                batch.drop_column("index_size")
