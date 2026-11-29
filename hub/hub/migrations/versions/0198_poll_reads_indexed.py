"""indexes for the reads a screen's poll makes of tasks and loops

Revision ID: 0198
Revises: 0197
Create Date: 2026-11-29 03:00:00.000000

`history-stays-bounded` FR-11 (task HSB-8). On the operator's database a poll burst missed its
budget with `GET /tasks` and `GET /loops` its slowest requests, and three of their reads walked a
whole table:

- every firing decision asks whether a candidate task has evidence, and who produced it, by
  `requirement_evidence.task_id`, which had no index: each ask read every evidence row, output and
  all (~4 ms each on the operator's database, three per loop with a candidate);
- the task list pages the project's tasks by `created_at`, read by scanning every task and sorting;
- the firing facts take each agent's and runner's newest allowance as `max(rowid)` grouped by
  `(agent, runner)`, which `ix_turn_usage_project_agent` could only answer by reading each row for
  its runner. That index is replaced by one over `(project_id, agent, runner)`, of which it was a
  prefix, so no index leads another (`test_database_statistics_and_indexes`);
- the task list and the agents list take each agent's latest moment as the maxima of its runs'
  `started_at`, `ended_at` and `last_heartbeat_at`, which read every run row of the agent. The
  index over `(project_id, agent)` is replaced by one that also carries the three, so the maxima
  come from the index alone (1.5 ms against 0.4 ms for four agents).

The four tables are analysed once the indexes exist (`ANALYZE`, sampled as the maintenance pass
samples, `db_maintenance.ANALYSIS_LIMIT`): with no statistics for an index the planner guessed, and
took the new `turn_usage` index over `ix_turn_usage_project_observed` for the accounting's newest
turns, sorting every row. The daily refresh would correct it, but only from its first pass.

Additive in effect: no row is changed, and each replaced index is a prefix of its replacement, so
every read it served is served still. Building them reads the four tables once, a few thousand rows
each on the operator's database. Each is guarded for its table missing and for being present
already (a database built by `create_all`). Rollback: the downgrade drops the four and restores the
two replaced, and the reads fall back to scanning.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0198"
down_revision = "0197"
branch_labels = None
depends_on = None

# (name, table, columns)
_INDEXES = (
    ("ix_requirement_evidence_task", "requirement_evidence", ["task_id"]),
    ("ix_tasks_project_created", "tasks", ["project_id", "created_at"]),
    ("ix_turn_usage_project_agent_runner", "turn_usage", ["project_id", "agent", "runner"]),
    (
        "ix_runs_project_agent_moments",
        "runs",
        ["project_id", "agent", "started_at", "ended_at", "last_heartbeat_at"],
    ),
)
#: `db_maintenance.ANALYSIS_LIMIT`, restated: a migration does not import the Hub.
_ANALYSIS_LIMIT = 1000
# Each a prefix of one above, which serves every read it did.
_REPLACED = (
    ("ix_turn_usage_project_agent", "turn_usage", ["project_id", "agent"]),
    ("ix_runs_project_agent", "runs", ["project_id", "agent"]),
)


def _state():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    indexes = {
        row[0]
        for row in bind.execute(sa.text("SELECT name FROM sqlite_master WHERE type = 'index'"))
    }
    return tables, indexes


def _has_columns(table: str, columns: list) -> bool:
    """Whether *table* has every one of *columns*: an upgrade from an early revision, or a test's
    stand-in table, can reach this with fewer."""
    have = {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}
    return set(columns) <= have


def upgrade() -> None:
    tables, existing = _state()
    built = set()
    for name, table, columns in _INDEXES:
        if table not in tables or not _has_columns(table, columns):
            continue
        if name not in existing:
            op.create_index(name, table, columns)
        built.add(table)
    for name, table, _columns in _REPLACED:
        # Only where its replacement now stands.
        if name in existing and table in built:
            op.drop_index(name, table_name=table)
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        bind.exec_driver_sql(f"PRAGMA analysis_limit={_ANALYSIS_LIMIT}")
        for table in sorted(built):
            bind.exec_driver_sql(f"ANALYZE {table}")


def downgrade() -> None:
    tables, existing = _state()
    for name, table, columns in _REPLACED:
        if table in tables and name not in existing and _has_columns(table, columns):
            op.create_index(name, table, columns)
    for name, table, _columns in reversed(_INDEXES):
        if name in existing:
            op.drop_index(name, table_name=table)
