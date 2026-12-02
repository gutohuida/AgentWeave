"""the pull-request host is one interface -- the per-project pull-request host setting

Revision ID: 0200
Revises: 0199
Create Date: 2026-12-01 20:00:00.000000

`the-pull-request-host-is-one-interface` (Tier 2), task `host-setting-and-explicit-github`, FR-4.
Adds `projects.pr_host` (String(32), not null, server default `auto`). Additive: every existing
row reads `auto`, which selects exactly the GitHub remote the Hub selected before this change.

Rollback: the downgrade drops the column (plain `DROP COLUMN`, SQLite 3.35+, as 0199 does); the
code before this change never reads it.

Guarded for a database without `projects` (an upgrade from an early revision) and for the column
already present (a database built by `create_all`) or already absent on downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0200"
down_revision = "0199"
branch_labels = None
depends_on = None


def _columns(conn) -> set | None:
    inspector = sa.inspect(conn)
    if "projects" not in inspector.get_table_names():
        return None
    return {c["name"] for c in inspector.get_columns("projects")}


def upgrade() -> None:
    present = _columns(op.get_bind())
    if present is None or "pr_host" in present:
        return
    op.add_column(
        "projects",
        sa.Column("pr_host", sa.String(32), nullable=False, server_default="auto"),
    )


def downgrade() -> None:
    present = _columns(op.get_bind())
    if present is not None and "pr_host" in present:
        op.execute(sa.text("ALTER TABLE projects DROP COLUMN pr_host"))
