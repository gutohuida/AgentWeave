"""Cited facts in build and review briefings -- the push log's fact columns

Revision ID: 0213
Revises: 0212
Create Date: 2026-12-09 15:00:00.000000

`builders-and-reviewers-get-the-facts-their-requirements-cite` (FR-7), task `facts-in-briefings`.
Five additive, nullable columns on `context_pushes`:

- `item_kind` (VARCHAR(16)): `fact` on a row of the cited-facts section; NULL on a lesson's row,
  every existing row's value.
- `fact_id` (VARCHAR(64)): the cited fact's vault id.
- `requirement_ids` (JSON): the identifiers of the served requirements citing it.
- `shown_in_full` (BOOLEAN): its claim shown in full, or listed by id and requirement only.
- `warning_kind` (VARCHAR(16)): the kind of warning it carried, NULL for a fact that stands.

`context_push_uses.kind` gains the value `read` (and `where` the value `vault_read`); both are free
string columns, so nothing changes there.

Hazard: this runs on the operator's live database at their next restart. Nothing is backfilled and
no existing value changes. Rollback: the downgrade drops the five columns; an older Hub ignores
them, so leaving them is also safe.

Guarded for a missing `context_pushes` (an upgrade starting from an early revision reaches this
with only that revision's tables), for columns `create_all` already built, and for each already
absent on downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0213"
down_revision = "0212"
branch_labels = None
depends_on = None

_TABLE = "context_pushes"
_COLUMNS = (
    ("item_kind", "VARCHAR(16)"),
    ("fact_id", "VARCHAR(64)"),
    ("requirement_ids", "JSON"),
    ("shown_in_full", "BOOLEAN"),
    ("warning_kind", "VARCHAR(16)"),
)


def _columns(conn) -> set:
    return {c["name"] for c in sa.inspect(conn).get_columns(_TABLE)}


def upgrade() -> None:
    conn = op.get_bind()
    if _TABLE not in set(sa.inspect(conn).get_table_names()):
        return
    present = _columns(conn)
    for column, kind in _COLUMNS:
        if column not in present:
            op.execute(sa.text(f"ALTER TABLE {_TABLE} ADD COLUMN {column} {kind}"))


def downgrade() -> None:
    conn = op.get_bind()
    if _TABLE not in set(sa.inspect(conn).get_table_names()):
        return
    present = _columns(conn)
    for column, _kind in reversed(_COLUMNS):
        if column in present:
            op.execute(sa.text(f"ALTER TABLE {_TABLE} DROP COLUMN {column}"))
