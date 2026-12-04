"""OpenCode is a fourth runner -- admit `opencode` as a runner CLI, and the project setting for a
repository's own OpenCode configuration

Revision ID: 0204
Revises: 0203
Create Date: 2026-12-03 18:00:00.000000

`opencode-is-a-fourth-runner` (Tier 2), task `registry-and-migration`, Contract. Two additive
changes, each a no-op over a database `create_all` already built at this schema:

- `runners.cli`'s `ck_runners_cli` is widened to admit `opencode`. SQLite cannot alter a CHECK
  constraint in place, so the table is recreated with `batch_alter_table(recreate="always")`, as
  `0112` did for copilot. No row changes.
- `projects.opencode_repo_config` (String(8), not null, server default `ignored`, constrained to
  `ignored` or `honoured`; FR-13, D7). Every existing project reads `ignored`, the default the
  operator chose. The constraint is the column's own, so a plain `DROP COLUMN` can remove it.

Rollback: the downgrade drops the column and narrows the constraint back to three CLIs, and
**refuses** while an `opencode` runner exists, rather than deleting it -- a runner is referenced by
agents and pools, and deleting one on a downgrade would silently unbind them (0112's rule). The
code before this change never reads the column.

Guarded for a missing `runners` or `projects` (an upgrade starting from an early revision reaches
this with only that revision's tables).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0204"
down_revision = "0203"
branch_labels = None
depends_on = None

_RUNNERS = "runners"
_CHECK = "ck_runners_cli"
_COLUMN = "opencode_repo_config"
_COLUMN_CHECK = "ck_projects_opencode_repo_config"
_WIDE = ("claude", "codex", "copilot", "opencode")
_NARROW = ("claude", "codex", "copilot")


def _tables(conn) -> set:
    return set(sa.inspect(conn).get_table_names())


def _runners_sql(conn) -> str:
    row = conn.execute(
        sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :name"),
        {"name": _RUNNERS},
    ).fetchone()
    return (row[0] or "") if row is not None else ""


def _replace_check(clis: tuple) -> None:
    with op.batch_alter_table(_RUNNERS, recreate="always") as batch_op:
        batch_op.drop_constraint(_CHECK, type_="check")
        batch_op.create_check_constraint(
            _CHECK, "cli IN (" + ", ".join(f"'{cli}'" for cli in clis) + ")"
        )


def _project_columns(conn) -> set:
    return {c["name"] for c in sa.inspect(conn).get_columns("projects")}


def upgrade() -> None:
    conn = op.get_bind()
    tables = _tables(conn)
    if "projects" not in tables:
        return
    # A database `create_all` built already admits opencode; recreating it anyway would rewrite
    # the table's SQL for nothing.
    if _RUNNERS in tables and "'opencode'" not in _runners_sql(conn):
        _replace_check(_WIDE)
    if _COLUMN not in _project_columns(conn):
        op.execute(
            sa.text(
                f"ALTER TABLE projects ADD COLUMN {_COLUMN} VARCHAR(8) DEFAULT 'ignored' NOT NULL "
                f"CONSTRAINT {_COLUMN_CHECK} CHECK ({_COLUMN} IN ('ignored', 'honoured'))"
            )
        )


def downgrade() -> None:
    conn = op.get_bind()
    tables = _tables(conn)
    if "projects" not in tables:
        return
    if _RUNNERS in tables:
        count = conn.execute(
            sa.text("SELECT COUNT(*) FROM runners WHERE cli = 'opencode'")
        ).scalar()
        if count:
            raise RuntimeError(
                f"Cannot downgrade below 0204: {count} runner(s) use the opencode CLI. Delete or "
                "rebind them first; this downgrade does not delete runners."
            )
    if _COLUMN in _project_columns(conn):
        op.execute(sa.text(f"ALTER TABLE projects DROP COLUMN {_COLUMN}"))
    if _RUNNERS in tables and "'opencode'" in _runners_sql(conn):
        _replace_check(_NARROW)
