"""OpenCode is a fourth runner -- the OpenCode providers a project sets up through the Hub

Revision ID: 0205
Revises: 0204
Create Date: 2026-12-03 20:00:00.000000

`opencode-is-a-fourth-runner` (Tier 2), task `opencode-home-and-sign-in`, D6 and the Contract's
OpenCode sign-ins route, which adds and removes a Hub-set provider for the project. One additive
change: `projects.opencode_providers` (JSON, nullable), `[{provider, api_key_var}]` -- a provider id
and the *name* of the variable holding its key; never the key. NULL, every existing project's
value, is none.

Rollback: the downgrade drops the column. The code before this change never reads it; a runner's
own `provider_config` (0204's) is untouched either way.

Guarded for a missing `projects` (an upgrade starting from an early revision reaches this with only
that revision's tables) and for a column `create_all` already built.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0205"
down_revision = "0204"
branch_labels = None
depends_on = None

_COLUMN = "opencode_providers"


def _columns(conn) -> set:
    return {c["name"] for c in sa.inspect(conn).get_columns("projects")}


def upgrade() -> None:
    conn = op.get_bind()
    if "projects" not in set(sa.inspect(conn).get_table_names()):
        return
    if _COLUMN not in _columns(conn):
        op.execute(sa.text(f"ALTER TABLE projects ADD COLUMN {_COLUMN} JSON"))


def downgrade() -> None:
    conn = op.get_bind()
    if "projects" not in set(sa.inspect(conn).get_table_names()):
        return
    if _COLUMN in _columns(conn):
        op.execute(sa.text(f"ALTER TABLE projects DROP COLUMN {_COLUMN}"))
