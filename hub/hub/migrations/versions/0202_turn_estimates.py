"""Spend in each harness's unit -- turns and worker calls gain an estimate and a billing

Revision ID: 0202
Revises: 0201
Create Date: 2026-12-02 19:00:00.000000

`spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate` (Tier 2), task
`record-estimates`, D1/D3: `turn_usage` and `worker_invocations` gain `estimated_usd_micros`
(a Codex or Copilot dollar estimate, fixed when the row is recorded), `price_ref` (the price it
was taken from) and `billing` (how a Claude turn's reported dollars were billed). All nullable,
and nothing is backfilled: a row recorded before this change stays unpriced (FR-6), so on the
operator's :8000 data this only adds the columns, and no running build's spend moves on upgrade.

Rollback: the downgrade drops the columns; an older Hub never reads them.

Guarded for a missing table, and per column for one already present (a database built by
`create_all`) or already absent on downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0202"
down_revision = "0201"
branch_labels = None
depends_on = None

_TABLES = ("turn_usage", "worker_invocations")


def _new_columns() -> list[sa.Column]:
    return [
        sa.Column("estimated_usd_micros", sa.Integer(), nullable=True),
        sa.Column("price_ref", sa.String(128), nullable=True),
        sa.Column("billing", sa.String(16), nullable=True),
    ]


def _columns(conn, table: str) -> set[str] | None:
    inspector = sa.inspect(conn)
    if table not in inspector.get_table_names():
        return None
    return {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    conn = op.get_bind()
    for table in _TABLES:
        present = _columns(conn, table)
        if present is None:
            continue
        missing = [c for c in _new_columns() if c.name not in present]
        if not missing:
            continue
        with op.batch_alter_table(table, recreate="never") as batch_op:
            for column in missing:
                batch_op.add_column(column)


def downgrade() -> None:
    conn = op.get_bind()
    for table in _TABLES:
        present = _columns(conn, table)
        if present is None:
            continue
        dropping = [c.name for c in _new_columns() if c.name in present]
        if not dropping:
            continue
        with op.batch_alter_table(table, recreate="never") as batch_op:
            for name in dropping:
                batch_op.drop_column(name)
