"""the vault's use funnel -- vault_searches, vault_reads and spec_requirements.facts

Revision ID: 0206
Revises: 0205
Create Date: 2026-12-04 19:00:00.000000

`agents-can-search-and-navigate-the-vault` (small; one additive migration, the design's Hazard),
FR-10. Everything here is additive, and no existing row is read, copied or changed:

- `vault_searches`: one row per agent search (agent, run, query, filters, shown ids, when).
- `vault_reads`: one row per agent read of an entry's first page (agent, run, entry, when), so that
  a read after a search in the same run is a query. `vault_fetches` and `vault_readers` hold counts
  without the run, and cannot answer it.
- `spec_requirements.facts` (JSON, nullable): the fact ids a requirement cites, written by the
  requirement index on its next pass over the document. NULL, every existing row's value, means not
  indexed since, not "cites none".

Rollback: the downgrade drops both tables and the column. The code before this change reads none of
them; the funnel's history is lost, the vault and the requirements are untouched.

Guarded for tables `create_all` already built and for a missing `spec_requirements` (an upgrade
starting from an early revision reaches this with only that revision's tables).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0206"
down_revision = "0205"
branch_labels = None
depends_on = None


def _tables(conn) -> set:
    return set(sa.inspect(conn).get_table_names())


def _requirement_columns(conn) -> set:
    return {c["name"] for c in sa.inspect(conn).get_columns("spec_requirements")}


def upgrade() -> None:
    conn = op.get_bind()
    tables = _tables(conn)
    if "vault_searches" not in tables:
        op.create_table(
            "vault_searches",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
            sa.Column("agent", sa.String(64), nullable=False),
            sa.Column("run_id", sa.String(64), nullable=False),
            sa.Column("query", sa.Text(), nullable=False),
            sa.Column("filters", sa.JSON(), nullable=False),
            sa.Column("shown_ids", sa.JSON(), nullable=False),
            sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_vault_searches_project_run", "vault_searches", ["project_id", "run_id"])
    if "vault_reads" not in tables:
        op.create_table(
            "vault_reads",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
            sa.Column("entry_id", sa.String(64), nullable=False),
            sa.Column("agent", sa.String(64), nullable=False),
            sa.Column("run_id", sa.String(64), nullable=False),
            sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_vault_reads_project_run", "vault_reads", ["project_id", "run_id"])
    if "spec_requirements" in tables and "facts" not in _requirement_columns(conn):
        op.execute(sa.text("ALTER TABLE spec_requirements ADD COLUMN facts JSON"))


def downgrade() -> None:
    conn = op.get_bind()
    tables = _tables(conn)
    if "spec_requirements" in tables and "facts" in _requirement_columns(conn):
        op.execute(sa.text("ALTER TABLE spec_requirements DROP COLUMN facts"))
    if "vault_reads" in tables:
        op.drop_index("ix_vault_reads_project_run", table_name="vault_reads")
        op.drop_table("vault_reads")
    if "vault_searches" in tables:
        op.drop_index("ix_vault_searches_project_run", table_name="vault_searches")
        op.drop_table("vault_searches")
