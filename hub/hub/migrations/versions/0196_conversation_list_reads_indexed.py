"""indexes for the reads every conversations list makes

Revision ID: 0196
Revises: 0195
Create Date: 2026-11-28 14:00:00.000000

`screens-stop-repeating-work-on-every-read` (task conversations-archive, FR-13). Every
`GET .../conversations` asks `operator_thread_ids` which conversations the operator wrote in, was
handed over to, or started from a checkpoint. The first walked every operator-origin queue entry's
row, content and all (14 ms on the operator's database, scaling with the inbox rather than with the
conversations listed); the other two searched the project's checkpoints and conversations row by
row. Three partial covering indexes answer them from the index alone.

Additive only: no row is changed. Building them reads `inbound_queue_entries`, `checkpoints` and
`conversations` once, each a few thousand rows on the operator's database. Each is guarded for its
table missing and for being present already (a database built by `create_all`). Rollback: the
downgrade drops the three, and the reads fall back to searching.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0196"
down_revision = "0195"
branch_labels = None
depends_on = None

# (name, table, columns, condition). The conditions are those `conversations.operator_thread_ids`
# names; SQLite uses a partial index only when the query states its condition literally.
_INDEXES = (
    (
        "ix_inbound_queue_operator_threads",
        "inbound_queue_entries",
        ["project_id", "conversation_id"],
        "origin_type = 'operator' AND task_id IS NULL AND review_task_id IS NULL "
        "AND conversation_id IS NOT NULL",
    ),
    (
        "ix_checkpoints_project_cutovers",
        "checkpoints",
        ["project_id", "conversation_id", "cut_over_to_conversation_id"],
        "cut_over_to_conversation_id IS NOT NULL",
    ),
    (
        "ix_conversations_project_started_from_checkpoint",
        "conversations",
        ["project_id", "id"],
        "started_from_checkpoint_id IS NOT NULL",
    ),
)


def _state():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    indexes = {
        row[0]
        for row in bind.execute(sa.text("SELECT name FROM sqlite_master WHERE type = 'index'"))
    }
    return tables, indexes


def upgrade() -> None:
    tables, existing = _state()
    for name, table, columns, condition in _INDEXES:
        if table not in tables or name in existing:
            continue
        op.create_index(name, table, columns, sqlite_where=sa.text(condition))


def downgrade() -> None:
    _tables, existing = _state()
    for name, table, _columns, _condition in reversed(_INDEXES):
        if name in existing:
            op.drop_index(name, table_name=table)
