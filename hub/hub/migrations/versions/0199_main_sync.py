"""local and remote main stay in sync -- the main_sync setting and the main_sync_state row

Revision ID: 0199
Revises: 0198
Create Date: 2026-11-30 18:30:00.000000

`local-and-github-main-stay-in-sync` (Tier 2), task `sync-core`, D8 and D9. Adds
`projects.main_sync` and `projects.main_sync_set_by_operator` (both off by default), and the
`main_sync_state` table, one row per project, written by every sync and read by every surface.

**The one existing value read:** `main_sync` is set to the project's `pr_landing` (D9: the sync is
on by default exactly where PR landing is on). On the operator's :8000 data this switches the sync
on for every project with PR landing on, and that Hub then pushes that project's main to its remote
on its first sync: the hazard the change names, ordered after today's drift is cleaned.

Rollback: the downgrade drops the table and the two columns (plain `DROP COLUMN`, SQLite 3.35+, as
0168 does); an older Hub ignores them anyway. Nothing the sync pushed is undone, since it never
force-pushes.

Guarded for a database without `projects` (an upgrade from an early revision) and for columns or
the table already present (a database built by `create_all`) or already absent on downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0199"
down_revision = "0198"
branch_labels = None
depends_on = None

_PROJECT_COLUMNS = ("main_sync", "main_sync_set_by_operator")
_TABLE = "main_sync_state"


def _tables(conn) -> set:
    return set(sa.inspect(conn).get_table_names())


def _columns(conn, table: str) -> set:
    return {c["name"] for c in sa.inspect(conn).get_columns(table)}


def upgrade() -> None:
    conn = op.get_bind()
    tables = _tables(conn)
    if "projects" not in tables:
        return
    present = _columns(conn, "projects")
    added_main_sync = "main_sync" not in present
    for name in _PROJECT_COLUMNS:
        if name not in present:
            op.add_column(
                "projects",
                sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.text("0")),
            )
    if added_main_sync and "pr_landing" in present:
        # D9: on by default exactly where PR landing is on.
        op.execute(sa.text("UPDATE projects SET main_sync = pr_landing"))
    if _TABLE not in tables:
        op.create_table(
            _TABLE,
            sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), primary_key=True),
            sa.Column("branch", sa.String(255), nullable=False),
            sa.Column("remote", sa.String(255), nullable=False),
            sa.Column("local_sha", sa.String(64), nullable=True),
            sa.Column("remote_sha", sa.String(64), nullable=True),
            sa.Column("local_only", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("remote_only", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("state", sa.String(32), nullable=False),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("conflicting_files", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("last_synced_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )


def downgrade() -> None:
    conn = op.get_bind()
    tables = _tables(conn)
    if _TABLE in tables:
        op.drop_table(_TABLE)
    if "projects" in tables:
        present = _columns(conn, "projects")
        for name in _PROJECT_COLUMNS:
            if name in present:
                op.execute(sa.text(f"ALTER TABLE projects DROP COLUMN {name}"))
