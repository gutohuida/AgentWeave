"""Copilot runs through its SDK -- runners gain a nullable transport

Revision ID: 0201
Revises: 0200
Create Date: 2026-12-01 20:30:00.000000

`copilot-runs-through-its-sdk-with-a-context-window-you-choose` (Tier 2), task `runner-transport`,
D1: a Copilot runner chooses its transport, `acp` or `sdk`. Nullable, and nothing is backfilled:
NULL reads as `acp`, so every runner stored before this change keeps running over ACP exactly as
before. On the operator's :8000 data this only adds the column.

Rollback: the downgrade drops the column; an older Hub ignores it anyway, and an SDK runner then
runs over ACP again. A session its SDK turns stored (`provider_session_cli` `copilot-sdk`) is not
`copilot`, so an older Hub's `foreign_session_cli` drops it too and starts a new one.

Guarded for a missing `runners`, as `0118` is, and for the column already present (a database
built by `create_all`) or already absent on downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0201"
down_revision = "0200"
branch_labels = None
depends_on = None

_TABLE = "runners"
_COLUMN = "transport"


def _columns(conn) -> set[str] | None:
    inspector = sa.inspect(conn)
    if _TABLE not in inspector.get_table_names():
        return None
    return {c["name"] for c in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    columns = _columns(op.get_bind())
    if columns is None or _COLUMN in columns:
        return
    with op.batch_alter_table(_TABLE, recreate="never") as batch_op:
        batch_op.add_column(sa.Column(_COLUMN, sa.String(8), nullable=True))


def downgrade() -> None:
    columns = _columns(op.get_bind())
    if columns is None or _COLUMN not in columns:
        return
    with op.batch_alter_table(_TABLE, recreate="never") as batch_op:
        batch_op.drop_column(_COLUMN)
