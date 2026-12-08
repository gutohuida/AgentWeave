"""Evidence is shown to fail without the change -- the tests evidence names, the project's test
paths, and the probe's rows

Revision ID: 0212
Revises: 0211
Create Date: 2026-12-08 22:30:00.000000

`evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible` (Tier 2), task
`schema-and-fields`, D10. Three additive changes:

- `requirement_evidence.tests` (JSON, nullable): the test ids a piece of test evidence names, each
  `{id, expect}`. NULL, every existing row's value, is none: older evidence reads `not_probed:
  no_tests`.
- `projects.test_paths` (JSON, nullable): the project's test-file patterns. NULL, every existing
  project's value, is `DEFAULT_TEST_PATHS`.
- `evidence_probes`: one row per evidence per hand-in, what the fails-on-base probe found.

`test_history.outcome` gains the value `skipped`; it is a free string column, so nothing changes.

Hazard: this runs on the operator's live database at their next restart. Nothing is backfilled and
no existing value changes. Rollback: the downgrade drops the table and the two columns; an older Hub
ignores all three, so leaving them is also safe.

Guarded for a missing `projects` (an upgrade starting from an early revision reaches this with only
that revision's tables), for columns and a table `create_all` already built, and for each already
absent on downgrade.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0212"
down_revision = "0211"
branch_labels = None
depends_on = None

_PROBES = "evidence_probes"
_COLUMNS = (("requirement_evidence", "tests"), ("projects", "test_paths"))


def _columns(conn, table: str) -> set:
    return {c["name"] for c in sa.inspect(conn).get_columns(table)}


def upgrade() -> None:
    conn = op.get_bind()
    tables = set(sa.inspect(conn).get_table_names())
    if "projects" not in tables:
        return
    for table, column in _COLUMNS:
        if table in tables and column not in _columns(conn, table):
            op.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN {column} JSON"))
    if _PROBES in tables or "requirement_evidence" not in tables:
        return
    op.create_table(
        _PROBES,
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("task_id", sa.String(64), sa.ForeignKey("tasks.id"), nullable=True),
        sa.Column(
            "evidence_id",
            sa.String(64),
            sa.ForeignKey("requirement_evidence.id"),
            nullable=False,
        ),
        sa.Column("tip_commit", sa.String(64), nullable=True),
        sa.Column("base_commit", sa.String(64), nullable=True),
        sa.Column("check_name", sa.String(255), nullable=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("results", sa.JSON(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "state IN ('running', 'probed', 'not_probed')", name="ck_evidence_probes_state"
        ),
    )
    op.create_index("ix_evidence_probes_evidence", _PROBES, ["evidence_id", "started_at"])
    op.create_index("ix_evidence_probes_task", _PROBES, ["task_id", "state"])


def downgrade() -> None:
    conn = op.get_bind()
    tables = set(sa.inspect(conn).get_table_names())
    if _PROBES in tables:
        op.drop_table(_PROBES)
    for table, column in _COLUMNS:
        if table in tables and column in _columns(conn, table):
            op.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN {column}"))
