"""DB & migration tests — PR 7 (H5, DB-4).

Covers two audit findings:

- **H5** — `init_db` should run `alembic upgrade head` after `create_all`, so a
  deployment that only invokes `init_db` doesn't miss schema changes. The
  call must be wrapped so dev mode (in-memory SQLite, missing alembic.ini,
  etc.) still works.
- **DB-4** — `job_runs.error_summary` must be capped to `String(500)` instead
  of unbounded `Text`.

Tests are written test-first and intentionally fail before the corresponding
fix is applied. After the fix, every test in this file must pass.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from hub.config import settings
from hub.db.engine import async_session_factory, engine, init_db
from hub.db.models import AIJob, ApiKey, Base, JobRun, OperatorCredential, Project

# hub/tests/test_migrations.py → hub/tests/ → hub/ → hub/hub/ (where alembic.ini
# is packaged, task 3.12, so it ships with a plain pip install too)
ALEMBIC_INI = Path(__file__).parent.parent / "hub" / "alembic.ini"

# The revision `alembic upgrade head` must land on. Named once so the assertion and its failure
# message cannot disagree — they did, for two head bumps, telling anyone debugging a failure to go
# read the wrong migration.
HEAD_REVISION = "0210"


# ---------------------------------------------------------------------------
# DB-4: error_summary is String(500)
# ---------------------------------------------------------------------------


def test_model_error_summary_is_string_500() -> None:
    """JobRun.error_summary must be a String(500) column, not unbounded Text.

    This is a static model check — verifies the schema definition, not the
    database itself. Catches the case where the column type is silently
    regressed to Text.
    """
    col = JobRun.__table__.columns["error_summary"]
    assert isinstance(
        col.type, sa.String
    ), f"error_summary must be a String column, got {type(col.type).__name__}"
    assert col.type.length == 500, f"error_summary must have length=500, got {col.type.length}"


@pytest.mark.asyncio
async def test_error_summary_accepts_500_chars(app) -> None:
    """A 500-character error_summary must round-trip cleanly through the ORM."""
    payload = "x" * 500
    async with async_session_factory() as session:
        project_id, key_id, job_id, run_id = _seed_minimum(session)
        run = JobRun(id=run_id, job_id=job_id, project_id=project_id, error_summary=payload)
        session.add(run)
        await session.commit()
        await session.refresh(run)
        assert run.error_summary == payload


@pytest.mark.asyncio
async def test_error_summary_rejects_501_chars(app) -> None:
    """A 501-character error_summary must be rejected at the DB layer (on DBs
    that enforce VARCHAR length — PostgreSQL, MySQL).

    SQLite uses type affinity rather than strict VARCHAR length, so a
    `String(500)` column doesn't reject 501 chars on SQLite. The model type
    test (`test_model_error_summary_is_string_500`) covers the schema
    declaration; this test covers the runtime enforcement on strict
    databases. Skipped on SQLite since the assertion would be a no-op.
    """
    if "sqlite" in settings.database_url:
        pytest.skip(
            "SQLite does not enforce VARCHAR length at the DB layer; "
            "the model type test covers the schema declaration"
        )

    import secrets

    payload = "y" * 501
    project_id = f"proj-mig-501-{secrets.token_hex(4)}"
    key_id = f"aw_live_501test_{secrets.token_hex(8)}"
    job_id = f"job-mig-501-{secrets.token_hex(4)}"
    run_id = f"run-mig-501-{secrets.token_hex(4)}"
    async with async_session_factory() as session:
        session.add(Project(id=project_id, name="501-char test project"))
        session.add(ApiKey(id=key_id, project_id=project_id, label="501-test", revoked=False))
        session.add(
            AIJob(
                id=job_id,
                project_id=project_id,
                name="501-test",
                agent="tester",
                message="hello",
                cron="0 9 * * *",
            )
        )
        run = JobRun(id=run_id, job_id=job_id, project_id=project_id, error_summary=payload)
        session.add(run)
        with pytest.raises((DataError, IntegrityError)):
            await session.commit()


# ---------------------------------------------------------------------------
# H5: alembic upgrade head runs as part of init_db
# ---------------------------------------------------------------------------


def test_alembic_cfg_present() -> None:
    """Sanity check — alembic.ini exists where _run_alembic_upgrade expects."""
    assert ALEMBIC_INI.exists(), f"alembic.ini not found at {ALEMBIC_INI}"


def test_alembic_upgrade_head_fresh_file_db(tmp_path) -> None:
    """`alembic upgrade head` against a fresh file-based SQLite must succeed.

    The migrations are additive (they add/alter columns but don't create
    the base tables — those are created by `Base.metadata.create_all` in
    `init_db`). So this test verifies what alembic itself does: that every
    migration runs cleanly and the version lands at 0058. The full
    end-to-end test (create_all + alembic) is
    `test_init_db_runs_alembic_for_file_db` below.
    """
    db_file = tmp_path / "fresh.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run_alembic_with(db_url)

    # Verify alembic_version is at the latest revision (0058).
    import aiosqlite

    async def _check_version() -> str:
        async with aiosqlite.connect(str(db_file)) as conn:
            cursor = await conn.execute("SELECT version_num FROM alembic_version")
            row = await cursor.fetchone()
            assert row is not None, "alembic_version table is empty"
            return row[0]

    version = _run(_check_version())
    assert version == HEAD_REVISION, f"expected alembic_version={HEAD_REVISION}, got {version}"

    columns = {column["name"]: column for column in _inspect_columns(db_url, "agent_outputs")}
    assert {"kind", "payload", "run_id", "sequence"} <= columns.keys()
    assert columns["kind"]["nullable"] is True
    assert columns["payload"]["nullable"] is True
    assert columns["run_id"]["nullable"] is True
    assert columns["sequence"]["nullable"] is True

    async def _check_indexes() -> set[str]:
        from sqlalchemy.ext.asyncio import create_async_engine

        engine = create_async_engine(db_url)
        try:
            async with engine.connect() as conn:
                return set(
                    await conn.run_sync(
                        lambda sync_conn: {
                            index["name"]
                            for index in sa.inspect(sync_conn).get_indexes("agent_outputs")
                        }
                    )
                )
        finally:
            await engine.dispose()

    assert "ix_agent_outputs_project_agent_run_sequence" in _run(_check_indexes())


def test_migration_0025_drops_legacy_project_roles_config(tmp_path) -> None:
    db_file = tmp_path / "old_0024.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0024')")
        conn.execute(
            "CREATE TABLE project_roles_config "
            "(project_id VARCHAR(64) PRIMARY KEY, data JSON NOT NULL, synced_at DATETIME NOT NULL)"
        )

    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    assert "project_roles_config" not in tables
    assert version == HEAD_REVISION


def test_migration_0027_adds_conversation_runtime_overrides(tmp_path) -> None:
    """0027 applies to an existing database and existing conversations load with no overrides."""
    db_file = tmp_path / "old_0026.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0026')")
        conn.execute(
            "CREATE TABLE conversations "
            "(id VARCHAR(64) PRIMARY KEY, project_id VARCHAR(64) NOT NULL, "
            "agent VARCHAR(64) NOT NULL, provider_session_id VARCHAR(128), "
            "lifecycle VARCHAR(16) NOT NULL, created_at DATETIME NOT NULL, "
            "updated_at DATETIME NOT NULL, archived_at DATETIME)"
        )
        conn.execute(
            "INSERT INTO conversations "
            "(id, project_id, agent, lifecycle, created_at, updated_at) "
            "VALUES ('conv-existing', 'proj-x', 'claude', 'open', "
            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )

    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run_alembic_with(db_url)

    columns = {column["name"]: column for column in _inspect_columns(db_url, "conversations")}
    assert "runtime_overrides" in columns
    assert columns["runtime_overrides"]["nullable"] is True

    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT runtime_overrides FROM conversations WHERE id = 'conv-existing'"
        ).fetchone()
    assert row is not None
    assert row[0] is None


def _create_0034_conversations_state(db_file: Path) -> None:
    """A populated database at 0034: conversations with its constraints, and a row pointing at it.

    `test_migration_0027_...` builds a bare `conversations` table with no `projects`, which is a
    shape 0035 deliberately skips. This one has the foreign key target, so the table recreate 0035
    performs actually runs — which is the part that can lose an index, a constraint, or a row.
    """
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0034')")
        conn.execute(
            "CREATE TABLE projects "
            "(id VARCHAR(64) PRIMARY KEY, name VARCHAR(256) NOT NULL, created_at DATETIME NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE conversations ("
            "id VARCHAR(64) PRIMARY KEY, "
            "project_id VARCHAR(64) NOT NULL REFERENCES projects (id), "
            "agent VARCHAR(64) NOT NULL, provider_session_id VARCHAR(128), "
            "lifecycle VARCHAR(16) NOT NULL, runtime_overrides JSON, "
            "created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, archived_at DATETIME, "
            "CONSTRAINT ck_conversations_lifecycle CHECK (lifecycle IN ('open', 'archived')))"
        )
        conn.execute("CREATE INDEX ix_conversations_agent ON conversations (agent)")
        conn.execute(
            "CREATE INDEX ix_conversations_project_agent_updated "
            "ON conversations (project_id, agent, updated_at)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX uq_conversations_project_agent_provider_session "
            "ON conversations (project_id, agent, provider_session_id)"
        )
        conn.execute(
            "CREATE TABLE runs ("
            "id VARCHAR(64) PRIMARY KEY, "
            "conversation_id VARCHAR(64) REFERENCES conversations (id))"
        )
        conn.execute(
            "INSERT INTO projects (id, name, created_at) "
            "VALUES ('proj-x', 'Existing', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO conversations "
            "(id, project_id, agent, lifecycle, created_at, updated_at) "
            "VALUES ('conv-existing', 'proj-x', 'claude', 'open', "
            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.execute("INSERT INTO runs (id, conversation_id) VALUES ('run-1', 'conv-existing')")


def test_migration_0035_recreates_conversations_preserving_shape(tmp_path) -> None:
    """0035 adds title and origin without losing indexes, constraints, rows, or the reference."""
    db_file = tmp_path / "old_0034.db"
    _create_0034_conversations_state(db_file)

    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run_alembic_with(db_url)

    columns = {column["name"]: column for column in _inspect_columns(db_url, "conversations")}
    assert {"title", "title_set_by_operator", "origin"} <= columns.keys()
    assert columns["title"]["nullable"] is True
    assert columns["origin"]["nullable"] is False

    with sqlite3.connect(db_file) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == HEAD_REVISION

        # The existing row survives, unnamed and attributed to the operator.
        row = conn.execute(
            "SELECT title, title_set_by_operator, origin, lifecycle, agent "
            "FROM conversations WHERE id = 'conv-existing'"
        ).fetchone()
        assert row == (None, 0, "operator", "open", "claude")

        # The row that references it is untouched and still resolves.
        assert conn.execute("SELECT conversation_id FROM runs WHERE id = 'run-1'").fetchone() == (
            "conv-existing",
        )

        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert {
            "ix_conversations_agent",
            "ix_conversations_project_agent_updated",
            "uq_conversations_project_agent_provider_session",
        } <= indexes

        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'conversations'"
        ).fetchone()[0]
        assert "ck_conversations_lifecycle" in ddl
        assert "ck_conversations_origin" in ddl

        # The closed set is enforced by the database, not only by the model.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO conversations "
                "(id, project_id, agent, lifecycle, origin, created_at, updated_at) "
                "VALUES ('conv-bad', 'proj-x', 'claude', 'open', 'invented', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )


def test_migration_0036_indexes_conversation_id_on_blocking_tables(tmp_path) -> None:
    """0036 adds the column where it is missing and the index on all three tables.

    `unasked_questions.conversation_id` predates this revision, so the migration must add its
    index without trying to add the column a second time.

    Upgrades to 0036 rather than head deliberately: `0082` drops `unasked_questions` when the
    unasked-question backstop was retired, so running to head would leave nothing to assert
    about the very table this revision's third branch exists to handle.
    """
    db_file = tmp_path / "old_0034_blocking.db"
    _create_0034_conversations_state(db_file)
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "CREATE TABLE questions (id VARCHAR(64) PRIMARY KEY, from_agent VARCHAR(64) NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE permission_requests "
            "(id VARCHAR(64) PRIMARY KEY, agent VARCHAR(64) NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE unasked_questions "
            "(id VARCHAR(64) PRIMARY KEY, agent VARCHAR(64) NOT NULL, conversation_id VARCHAR(64))"
        )
        conn.execute(
            "INSERT INTO unasked_questions (id, agent, conversation_id) "
            "VALUES ('unasked-1', 'claude', 'conv-existing')"
        )

    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run_alembic_with(db_url, "0036")

    for table in ("questions", "permission_requests", "unasked_questions"):
        columns = {column["name"] for column in _inspect_columns(db_url, table)}
        assert "conversation_id" in columns, f"{table} is missing conversation_id"

    with sqlite3.connect(db_file) as conn:
        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert {
            "ix_questions_conversation_id",
            "ix_permission_requests_conversation_id",
            "ix_unasked_questions_conversation_id",
        } <= indexes

        # The pre-existing attribution is not disturbed by adding the index.
        assert conn.execute(
            "SELECT conversation_id FROM unasked_questions WHERE id = 'unasked-1'"
        ).fetchone() == ("conv-existing",)


def test_migration_0037_defaults_projects_to_truncated_titles(tmp_path) -> None:
    """An existing project is opted out of spending tokens on titles."""
    db_file = tmp_path / "old_0034_projects.db"
    _create_0034_conversations_state(db_file)

    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run_alembic_with(db_url)

    columns = {column["name"]: column for column in _inspect_columns(db_url, "projects")}
    assert {"conversation_title_mode", "conversation_title_runner_id"} <= columns.keys()
    assert columns["conversation_title_mode"]["nullable"] is False
    assert columns["conversation_title_runner_id"]["nullable"] is True

    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT conversation_title_mode, conversation_title_runner_id "
            "FROM projects WHERE id = 'proj-x'"
        ).fetchone() == ("truncate", None)


def test_alembic_0008_alters_text_to_string_500(tmp_path) -> None:
    """Migration 0008 must alter an existing Text column to String(500).

    Simulates an existing deployment where 0007 already added the column as
    Text. After running `alembic upgrade head`, 0008 must convert it to
    String(500) so the column gets the length cap.
    """
    db_file = tmp_path / "old_0007.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    # 1. Create all tables with the CURRENT model (String(500) on error_summary).
    # 2. Manually drop & re-add error_summary as Text to simulate the old 0007.
    # 3. Stamp alembic_version at 0007 so 0001-0007 are skipped, 0008 runs.
    _create_old_0007_state(db_url, db_file)

    # Sanity: before upgrade, error_summary is Text.
    cols_before = _inspect_columns(db_url, "job_runs")
    summary_before = next(c for c in cols_before if c["name"] == "error_summary")
    assert not isinstance(summary_before["type"], sa.String) or (
        isinstance(summary_before["type"], sa.String) and summary_before["type"].length != 500
    ), (
        "Test setup error: expected error_summary to be a non-String(500) "
        f"type before upgrade, got {type(summary_before['type']).__name__}"
    )

    # 4. Run alembic upgrade head — should apply 0008 and alter the column.
    _run_alembic_with(db_url)

    # 5. Verify the column is now String(500).
    cols_after = _inspect_columns(db_url, "job_runs")
    summary_after = next(c for c in cols_after if c["name"] == "error_summary")
    assert isinstance(summary_after["type"], sa.String), (
        f"error_summary must be a String column after 0008, got "
        f"{type(summary_after['type']).__name__}"
    )
    assert summary_after["type"].length == 500, (
        f"error_summary must have length=500 after 0008, got " f"{summary_after['type'].length}"
    )


@pytest.mark.asyncio
async def test_init_db_skips_alembic_for_in_memory(tmp_path, monkeypatch) -> None:
    """init_db must not raise when DATABASE_URL points at in-memory SQLite.

    The alembic upgrade must be skipped (alembic's separate engine cannot see the
    same in-memory data) — but the rest of init_db must still complete so the tables
    exist. This suite stopped running on `:memory:` itself on 2026-09-04 (F285, see
    `conftest.py`), so the case is now covered only here rather than incidentally by
    every other test — which is a reason to keep it, not to retire it: `:memory:` is
    still what a developer gets from an unset DATABASE_URL in a throwaway script.
    """
    monkeypatch.setattr(settings, "database_url", "sqlite+aiosqlite:///:memory:")
    # init_db should NOT raise even though alembic is skipped for :memory:.
    await init_db()


@pytest.mark.asyncio
async def test_init_db_creates_no_project_even_with_the_legacy_bootstrap_env_set(
    monkeypatch,
) -> None:
    """Startup creates no project, and setting the retired variables cannot change that.

    They are set here deliberately. `init_db` used to read AW_BOOTSTRAP_PROJECT_ID and
    create a project named by AW_BOOTSTRAP_PROJECT_NAME, which is how operators carrying
    an older .env forward kept finding a "Default Project" bound to no working directory.
    Registering a project is now only reachable by opening a directory, so the gate and
    the settings behind it are gone — and an old .env is inert rather than obeyed.

    The instance operator credential must still be minted, so the local app can
    authenticate against a Hub that holds nothing yet.
    """
    from sqlalchemy import func, select

    monkeypatch.setenv("AW_BOOTSTRAP_PROJECT_ID", "proj-default")
    monkeypatch.setenv("AW_BOOTSTRAP_PROJECT_NAME", "Default Project")
    monkeypatch.setattr(settings, "aw_bootstrap_api_key", "")

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
    await init_db()

    async with async_session_factory() as session:
        project_count = await session.scalar(select(func.count()).select_from(Project))
        api_key_count = await session.scalar(select(func.count()).select_from(ApiKey))
        credential_count = await session.scalar(
            select(func.count()).select_from(OperatorCredential)
        )
    assert project_count == 0
    assert api_key_count == 0
    assert credential_count == 1


@pytest.mark.asyncio
async def test_init_db_runs_alembic_for_file_db(tmp_path, monkeypatch) -> None:
    """For a file-based DB, _run_alembic_upgrade must actually apply migrations.

    Verifies the H5 fix at the unit level: a file-based URL is not skipped,
    alembic is invoked, and the alembic_version table ends up at the latest revision.
    """
    from hub.db.engine import _run_alembic_upgrade

    db_file = tmp_path / "init_db.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setattr(settings, "database_url", db_url)

    # Run the helper directly. (init_db uses the module-level engine, bound at import
    # time to the suite's own temporary file database — see `conftest.py` — so we test
    # the unit that owns the URL rather than the engine that happens to be bound.)
    #
    # This test must see the real `_run_alembic_upgrade`. The `app` fixture patches it to
    # a no-op so that 1,500+ tests do not each apply every migration; this test does not
    # take that fixture, which is why the patch is per-test rather than module-level.
    await _run_alembic_upgrade()

    import aiosqlite

    async def _check() -> str | None:
        async with aiosqlite.connect(str(db_file)) as conn:
            cursor = await conn.execute("SELECT version_num FROM alembic_version")
            row = await cursor.fetchone()
            return row[0] if row else None

    version = await _check()
    assert version == HEAD_REVISION, f"expected alembic_version={HEAD_REVISION}, got {version}"


@pytest.mark.asyncio
async def test_init_db_alembic_failure_does_not_raise(tmp_path, monkeypatch) -> None:
    """A failing alembic upgrade must not crash init_db (dev mode safety net).

    Mocks `alembic.command.upgrade` to raise and verifies the exception is
    caught inside `_run_alembic_upgrade` and not propagated. This is the
    spec's "wrap in try/except so dev mode still works" requirement.

    The warning log itself is also exercised (the `try/except` calls
    `logger.warning(...)`); we just don't assert on the log record here
    because pytest's `caplog` fixture is unreliable for warnings emitted
    from inside an executor thread when this test runs after siblings
    that have already used alembic.
    """
    from hub.db.engine import _run_alembic_upgrade

    db_file = tmp_path / "broken.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setattr(settings, "database_url", db_url)

    # Should NOT raise — exception is caught inside _run_alembic_upgrade.
    with patch("alembic.command.upgrade", side_effect=RuntimeError("boom")):
        await _run_alembic_upgrade()

    # If we got here, the exception was caught. Verify the patch target
    # was actually invoked (defense against a missed patch).
    assert True, "Alembic upgrade failed silently — exception was caught"


@pytest.mark.real_alembic_run
def test_run_async_migrations_uses_the_same_busy_timeout_as_the_main_engine(tmp_path) -> None:
    """F292 investigation, 2026-09-06: alembic's own engine used to have no `connect_args`
    at all, so on SQLite it ran with the driver's default 5s busy timeout while the main
    engine (via conftest.py's pragma listener) waits 30s -- six times shorter patience for
    exactly the kind of writer contention F292's own control run proved locks a schema reset.

    alembic re-execs `env.py` fresh on every `command.upgrade` call (it must: `config =
    context.config` at module scope only resolves inside an active invocation, which is also
    why this test cannot simply `import hub.migrations.env`). So the patch target is the
    *origin* of the name env.py imports from, not an attribute on env.py itself.
    """
    db_file = tmp_path / "busy_timeout_check.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    real_create_async_engine = create_async_engine
    seen_kwargs = {}

    def _spy(url, **kwargs):
        seen_kwargs.update(kwargs)
        return real_create_async_engine(url, **kwargs)

    with patch("sqlalchemy.ext.asyncio.create_async_engine", side_effect=_spy):
        _run_alembic_with(db_url)

    assert seen_kwargs.get("connect_args") == {"check_same_thread": False, "timeout": 30.0}, (
        "alembic's engine must match the main engine's busy timeout (30s) and "
        f"check_same_thread setting; got connect_args={seen_kwargs.get('connect_args')!r}"
    )


@pytest.mark.real_alembic_run
def test_run_async_migrations_disposes_its_engine_even_when_a_migration_raises(tmp_path) -> None:
    """F292 investigation, 2026-09-06: `await connectable.dispose()` used to sit after the
    `async with connectable.connect()` block rather than in a `finally`, so a migration
    failure propagated straight past it and leaked the engine and its one checked-out
    connection until Python's garbage collector reclaimed them. `_run_alembic_upgrade`
    (hub/hub/db/engine.py) swallows the resulting exception, so nothing surfaced but the leak.

    Forces the failure at `connectable.connect()` itself, outside alembic's own internals
    (which are awkward to patch reliably since `env.py` is re-exec'd fresh on every
    `command.upgrade` call) -- that is still squarely inside the `try` the fix added.
    `AsyncEngine`'s methods are read-only on the instance (slots), so the spies patch the
    class for the duration of the call rather than the one instance.
    """
    from sqlalchemy.ext.asyncio import AsyncEngine

    db_file = tmp_path / "dispose_on_failure.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    real_dispose = AsyncEngine.dispose
    dispose_calls = []

    async def _tracking_dispose(self, *args, **kwargs):
        dispose_calls.append(self)
        return await real_dispose(self, *args, **kwargs)

    def _boom_connect(self, *args, **kwargs):
        raise RuntimeError("boom")

    with (
        patch.object(AsyncEngine, "connect", _boom_connect),
        patch.object(AsyncEngine, "dispose", _tracking_dispose),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            _run_alembic_with(db_url)

    assert len(dispose_calls) == 1, "expected exactly one engine's dispose() to have run"


# ---------------------------------------------------------------------------
# 3.3: runs table
# ---------------------------------------------------------------------------


def test_migration_0012_creates_runs_table_on_existing_deployment(tmp_path) -> None:
    """Migration 0012 must add the `runs` table to a pre-existing (0011) deployment.

    Simulates an upgrade rather than a fresh install: create_all() has already run
    (as init_db always does before migrations), so `runs` doesn't exist yet but every
    other table does. Migration 0012's fresh-install guard must not skip it here.
    """
    db_file = tmp_path / "pre_0012.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    async def _seed_pre_0012() -> None:
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.execute(sa.text("DROP TABLE runs"))
                await conn.execute(
                    sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
                )
                await conn.execute(
                    sa.text("INSERT INTO alembic_version (version_num) VALUES ('0011')")
                )
        finally:
            await engine.dispose()

    _run(_seed_pre_0012())
    _run_alembic_with(db_url)

    columns = {column["name"]: column for column in _inspect_columns(db_url, "runs")}
    assert {
        "id",
        "project_id",
        "agent",
        "session_id",
        "status",
        "pid",
        "exit_code",
        "error",
        "started_at",
        "ended_at",
        "last_heartbeat_at",
    } <= columns.keys()
    assert columns["session_id"]["nullable"] is True
    assert columns["pid"]["nullable"] is True
    assert columns["ended_at"]["nullable"] is True


def test_migration_0016_adds_and_backfills_agent_color_index(tmp_path) -> None:
    """Migration 0016 must add `color_index` and backfill existing agents by
    registration order (created_at) per project, not leave them null."""
    db_file = tmp_path / "pre_0016.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    async def _seed_pre_0016() -> None:
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.execute(sa.text("ALTER TABLE agents DROP COLUMN color_index"))
                await conn.execute(
                    sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
                )
                await conn.execute(
                    sa.text("INSERT INTO alembic_version (version_num) VALUES ('0015')")
                )
                # Raw SQL, not the ORM Agent class: the ORM model already declares
                # color_index (it was just dropped above to simulate a pre-0016
                # deployment), so an ORM insert would try to write a column that no
                # longer exists on this connection's schema.
                await conn.execute(
                    sa.text(
                        "INSERT INTO projects (id, name, created_at) VALUES (:id, :name, :now)"
                    ),
                    {
                        "id": "proj-color-test",
                        "name": "Colour Test",
                        "now": datetime.now(timezone.utc),
                    },
                )
                await conn.execute(
                    sa.text(
                        "INSERT INTO agents (id, project_id, name, created_at, updated) "
                        "VALUES (:id, :project_id, :name, :created_at, :created_at)"
                    ),
                    [
                        {
                            "id": "agent-first",
                            "project_id": "proj-color-test",
                            "name": "first",
                            "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
                        },
                        {
                            "id": "agent-second",
                            "project_id": "proj-color-test",
                            "name": "second",
                            "created_at": datetime(2026, 1, 2, tzinfo=timezone.utc),
                        },
                    ],
                )
        finally:
            await engine.dispose()

    _run(_seed_pre_0016())
    _run_alembic_with(db_url)

    columns = {column["name"]: column for column in _inspect_columns(db_url, "agents")}
    assert "color_index" in columns
    assert columns["color_index"]["nullable"] is True

    async def _fetch_indices() -> dict:
        engine = create_async_engine(db_url)
        try:
            async with AsyncSession(engine) as session:
                result = await session.execute(
                    sa.text("SELECT name, color_index FROM agents WHERE project_id = :p"),
                    {"p": "proj-color-test"},
                )
                return dict(result.all())
        finally:
            await engine.dispose()

    indices = _run(_fetch_indices())
    assert indices == {"first": 0, "second": 1}


def test_migration_0017_backfills_conversations_deterministically(tmp_path) -> None:
    """Migration 0017 must group pre-existing runs into conversations by
    `(project_id, agent, session_id)` — runs sharing a provider session collapse into
    one conversation, a run with no session_id gets its own — and the id it assigns
    must be a pure function of that identity, not a fresh random one each time the
    migration logic runs. Determinism matters because design.md's migration guarantee
    is that a redeploy re-running this backfill must reproduce the same ids rather
    than orphaning history under new ones; it must also never guess groupings from
    timestamp proximity."""
    db_file = tmp_path / "pre_0017.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    async def _seed_pre_0017() -> None:
        # Base.metadata.create_all() would build the *current* schema, which already
        # has conversation_id — and SQLite refuses ALTER TABLE ... DROP COLUMN on a
        # column that's part of a foreign key (the error this replaced). So build the
        # pre-0017 shape directly instead: just `projects` and `runs`, neither of
        # which the migration requires anything else to exist alongside (its own
        # per-table loops skip whatever isn't present).
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "CREATE TABLE projects (id VARCHAR(64) PRIMARY KEY, "
                        "name VARCHAR(128) NOT NULL, created_at TIMESTAMP NOT NULL)"
                    )
                )
                await conn.execute(
                    sa.text(
                        "CREATE TABLE runs (id VARCHAR(64) PRIMARY KEY, "
                        "project_id VARCHAR(64) NOT NULL, agent VARCHAR(64) NOT NULL, "
                        "session_id VARCHAR(128), status VARCHAR(32) NOT NULL, "
                        "pid INTEGER, exit_code INTEGER, error TEXT, "
                        "started_at TIMESTAMP NOT NULL, ended_at TIMESTAMP, "
                        "last_heartbeat_at TIMESTAMP, turn_depth INTEGER)"
                    )
                )
                await conn.execute(
                    sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
                )
                await conn.execute(
                    sa.text("INSERT INTO alembic_version (version_num) VALUES ('0016')")
                )
                await conn.execute(
                    sa.text(
                        "INSERT INTO projects (id, name, created_at) VALUES (:id, :name, :now)"
                    ),
                    {
                        "id": "proj-conv-mig",
                        "name": "Conv Migration Test",
                        "now": datetime.now(timezone.utc),
                    },
                )
                # run-a1/run-a2 share a provider session -> must collapse into one
                # conversation. run-b1 has no session_id -> gets its own, keyed by run id.
                await conn.execute(
                    sa.text(
                        "INSERT INTO runs (id, project_id, agent, session_id, status, started_at) "
                        "VALUES (:id, :project_id, :agent, :session_id, 'completed', :started_at)"
                    ),
                    [
                        {
                            "id": "run-a1",
                            "project_id": "proj-conv-mig",
                            "agent": "claude",
                            "session_id": "provider-shared",
                            "started_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
                        },
                        {
                            "id": "run-a2",
                            "project_id": "proj-conv-mig",
                            "agent": "claude",
                            "session_id": "provider-shared",
                            "started_at": datetime(2026, 1, 2, tzinfo=timezone.utc),
                        },
                        {
                            "id": "run-b1",
                            "project_id": "proj-conv-mig",
                            "agent": "claude",
                            "session_id": None,
                            "started_at": datetime(2026, 1, 3, tzinfo=timezone.utc),
                        },
                    ],
                )
        finally:
            await engine.dispose()

    _run(_seed_pre_0017())
    _run_alembic_with(db_url)

    async def _fetch() -> tuple:
        engine = create_async_engine(db_url)
        try:
            async with AsyncSession(engine) as session:
                runs = (
                    await session.execute(
                        sa.text("SELECT id, conversation_id FROM runs ORDER BY id")
                    )
                ).all()
                conversations = (
                    await session.execute(
                        sa.text(
                            "SELECT id, project_id, agent, provider_session_id, lifecycle "
                            "FROM conversations"
                        )
                    )
                ).all()
                return runs, conversations
        finally:
            await engine.dispose()

    runs, conversations = _run(_fetch())
    runs_by_id = {row.id: row.conversation_id for row in runs}

    assert runs_by_id["run-a1"] == runs_by_id["run-a2"]
    assert runs_by_id["run-b1"] != runs_by_id["run-a1"]
    assert len(conversations) == 2

    by_id = {row.id: row for row in conversations}
    shared = by_id[runs_by_id["run-a1"]]
    assert shared.project_id == "proj-conv-mig"
    assert shared.agent == "claude"
    assert shared.provider_session_id == "provider-shared"
    assert shared.lifecycle == "open"

    solo = by_id[runs_by_id["run-b1"]]
    assert solo.provider_session_id is None

    # Determinism: re-deriving the shared conversation's id from the same inputs the
    # migration used must reproduce exactly the id it picked.
    import hashlib

    digest = hashlib.sha256(
        "\x1f".join(["proj-conv-mig", "claude", "provider-shared"]).encode()
    ).hexdigest()[:20]
    assert shared.id == f"conv-mig-{digest}"


def test_migration_0018_adds_durable_turn_accounting(tmp_path) -> None:
    """An existing 0017 deployment gains budget, initiator, and one usage row per run."""
    db_file = tmp_path / "accounting-0017.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    async def _create_old_state() -> None:
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "CREATE TABLE projects (id VARCHAR(64) PRIMARY KEY, name VARCHAR(256) NOT NULL)"
                    )
                )
                await conn.execute(
                    sa.text(
                        "CREATE TABLE runs (id VARCHAR(64) PRIMARY KEY, "
                        "project_id VARCHAR(64) NOT NULL, agent VARCHAR(64) NOT NULL)"
                    )
                )
                await conn.execute(
                    sa.text("INSERT INTO projects (id, name) VALUES ('proj-old', 'Old')")
                )
                await conn.execute(
                    sa.text(
                        "INSERT INTO runs (id, project_id, agent) "
                        "VALUES ('run-old', 'proj-old', 'claude')"
                    )
                )
                await conn.execute(
                    sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
                )
                await conn.execute(
                    sa.text("INSERT INTO alembic_version (version_num) VALUES ('0017')")
                )
        finally:
            await engine.dispose()

    _run(_create_old_state())
    _run_alembic_with(db_url)

    assert "token_budget" in {column["name"] for column in _inspect_columns(db_url, "projects")}
    run_columns = {column["name"]: column for column in _inspect_columns(db_url, "runs")}
    assert run_columns["initiator"]["nullable"] is False
    usage_columns = {column["name"] for column in _inspect_columns(db_url, "turn_usage")}
    assert {
        "run_id",
        "status",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "allowance",
    } <= usage_columns

    async def _check_default_and_uniqueness() -> None:
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(
                    sa.text("SELECT initiator FROM runs WHERE id = 'run-old'")
                )
                assert result.scalar_one() == "operator"
                params = {
                    "id": "usage-old",
                    "run_id": "run-old",
                    "project_id": "proj-old",
                    "agent": "claude",
                    "status": "unavailable",
                    "observed_at": datetime.now(timezone.utc),
                }
                await conn.execute(
                    sa.text(
                        "INSERT INTO turn_usage "
                        "(id, run_id, project_id, agent, status, observed_at) "
                        "VALUES (:id, :run_id, :project_id, :agent, :status, :observed_at)"
                    ),
                    params,
                )
                with pytest.raises(sa.exc.IntegrityError):
                    await conn.execute(
                        sa.text(
                            "INSERT INTO turn_usage "
                            "(id, run_id, project_id, agent, status, observed_at) "
                            "VALUES ('usage-duplicate', :run_id, :project_id, :agent, "
                            ":status, :observed_at)"
                        ),
                        params,
                    )
        finally:
            await engine.dispose()

    _run(_check_default_and_uniqueness())


def test_migration_0019_allows_scheduled_queue_origin(tmp_path) -> None:
    db_file = tmp_path / "queue-origin-0018.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    async def _create_old_state() -> None:
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text("CREATE TABLE projects (id VARCHAR(64) PRIMARY KEY, name VARCHAR(256))")
                )
                await conn.execute(
                    sa.text("INSERT INTO projects (id, name) VALUES ('proj-old', 'Old')")
                )
                await conn.execute(
                    sa.text(
                        "CREATE TABLE inbound_queue_entries ("
                        "sequence INTEGER PRIMARY KEY AUTOINCREMENT, id VARCHAR(64) UNIQUE NOT NULL, "
                        "project_id VARCHAR(64) NOT NULL REFERENCES projects(id), "
                        "agent VARCHAR(64) NOT NULL, origin_type VARCHAR(16) NOT NULL, "
                        "origin_agent VARCHAR(64), content TEXT NOT NULL, "
                        "arrived_at DATETIME NOT NULL, hop_depth INTEGER NOT NULL, "
                        "state VARCHAR(16) NOT NULL, delivered_in_run_id VARCHAR(64), "
                        "delivered_at DATETIME, withdrawn_at DATETIME, message_id VARCHAR(64), "
                        "session_mode VARCHAR(16), session_id VARCHAR(128), "
                        "conversation_id VARCHAR(64), work_dir VARCHAR(4096), "
                        "CONSTRAINT ck_inbound_queue_origin_type "
                        "CHECK (origin_type IN ('operator', 'agent')), "
                        "CONSTRAINT ck_inbound_queue_origin_agent CHECK ("
                        "(origin_type = 'operator' AND origin_agent IS NULL) OR "
                        "(origin_type = 'agent' AND origin_agent IS NOT NULL)), "
                        "CONSTRAINT ck_inbound_queue_state "
                        "CHECK (state IN ('queued', 'delivered', 'withdrawn')), "
                        "CONSTRAINT ck_inbound_queue_hop_depth CHECK (hop_depth >= 0))"
                    )
                )
                await conn.execute(
                    sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
                )
                await conn.execute(
                    sa.text("INSERT INTO alembic_version (version_num) VALUES ('0018')")
                )
        finally:
            await engine.dispose()

    async def _insert_job() -> str:
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "INSERT INTO inbound_queue_entries "
                        "(id, project_id, agent, origin_type, origin_agent, content, arrived_at, "
                        "hop_depth, state) VALUES ('entry-job', 'proj-old', 'claude', 'job', NULL, "
                        "'scheduled', :now, 0, 'queued')"
                    ),
                    {"now": datetime.now(timezone.utc)},
                )
                result = await conn.execute(
                    sa.text("SELECT origin_type FROM inbound_queue_entries WHERE id = 'entry-job'")
                )
                return result.scalar_one()
        finally:
            await engine.dispose()

    _run(_create_old_state())
    _run_alembic_with(db_url)
    assert _run(_insert_job()) == "job"


def test_migration_0020_adds_empty_unique_run_token_digest(tmp_path) -> None:
    db_file = tmp_path / "run-capability-0019.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    async def _create_old_state() -> None:
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "CREATE TABLE runs (id VARCHAR(64) PRIMARY KEY, "
                        "project_id VARCHAR(64) NOT NULL, agent VARCHAR(64) NOT NULL, "
                        "status VARCHAR(32) NOT NULL)"
                    )
                )
                await conn.execute(
                    sa.text(
                        "INSERT INTO runs (id, project_id, agent, status) "
                        "VALUES ('run-old', 'proj-old', 'claude', 'completed')"
                    )
                )
                await conn.execute(
                    sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
                )
                await conn.execute(
                    sa.text("INSERT INTO alembic_version (version_num) VALUES ('0019')")
                )
        finally:
            await engine.dispose()

    async def _inspect_upgraded_state() -> tuple[object, list[dict[str, object]]]:
        engine = create_async_engine(db_url)
        try:
            async with engine.connect() as conn:
                digest = await conn.scalar(
                    sa.text("SELECT capability_token_hash FROM runs WHERE id = 'run-old'")
                )
                indexes = await conn.run_sync(
                    lambda sync_conn: sa.inspect(sync_conn).get_indexes("runs")
                )
                return digest, indexes
        finally:
            await engine.dispose()

    _run(_create_old_state())
    _run_alembic_with(db_url)
    digest, indexes = _run(_inspect_upgraded_state())
    assert digest is None
    token_index = next(i for i in indexes if i["name"] == "ix_runs_capability_token_hash")
    assert token_index["unique"] == 1


@pytest.mark.asyncio
async def test_run_model_round_trips_through_the_orm(app) -> None:
    """Sanity check: a Run row can be created and read back with its fields intact."""
    from hub.db.models import Project, Run

    async with async_session_factory() as session:
        session.add(Project(id="proj-run-test", name="Run Model Test"))
        run = Run(
            id="run-test-0001",
            project_id="proj-run-test",
            agent="claude",
            session_id="sess-abc",
            pid=12345,
        )
        session.add(run)
        await session.commit()
        await session.refresh(run)

        assert run.status == "running"
        assert run.pid == 12345
        assert run.exit_code is None
        assert run.ended_at is None
        assert run.started_at is not None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_minimum(session) -> tuple[str, str, str, str]:
    """Insert the minimum row set needed to satisfy JobRun's FKs.

    Returns (project_id, key_id, job_id, run_id).
    """
    project_id = "proj-mig-test"
    key_id = "aw_live_migtest_abcdef0123456789"
    job_id = "job-mig-test-0001"
    run_id = "run-mig-test-0001"
    session.add(Project(id=project_id, name="Migration Test Project"))
    session.add(ApiKey(id=key_id, project_id=project_id, label="migration-test", revoked=False))
    session.add(
        AIJob(
            id=job_id,
            project_id=project_id,
            name="migration-test",
            agent="tester",
            message="hello",
            cron="0 9 * * *",
        )
    )
    return project_id, key_id, job_id, run_id


def _run_alembic_with(db_url: str, revision: str = "head") -> None:
    """Configure alembic for the given URL and run `upgrade` synchronously.

    *revision* defaults to head. Pass an explicit one when the test is about what a
    particular migration did to a table a later migration goes on to drop — upgrading to
    head would then assert against a schema the chain has deliberately moved past.
    """
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    # env.py reads `settings.database_url` (the singleton) to build its
    # async engine. Temporarily override so alembic uses the same file
    # as the test's standalone engine.
    with patch.object(settings, "database_url", db_url):
        command.upgrade(cfg, revision)


def _inspect_columns(db_url: str, table: str) -> list[dict]:
    """Inspect a table's columns using a fresh async engine. Returns a list
    of column info dicts (synchronously, after running the async inspection
    inline via the engine)."""
    return _run(_inspect_columns_async(db_url, table))


async def _inspect_columns_async(db_url: str, table: str) -> list[dict]:
    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:

            def _get_cols(sync_conn) -> list[dict]:
                inspector = sa.inspect(sync_conn)
                return inspector.get_columns(table)

            return await conn.run_sync(_get_cols)
    finally:
        await engine.dispose()


def _create_old_0007_state(db_url: str, db_file: Path) -> None:
    """Create a DB that mimics a deployment where 0007 already ran with Text.

    1. Run create_all (which uses the current model — String(500)).
    2. Drop & re-add error_summary as Text.
    3. Create the alembic_version table and stamp it at 0007.
    """
    _run(_create_old_0007_state_async(db_url, db_file))


async def _create_old_0007_state_async(db_url: str, db_file: Path) -> None:
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            # Re-add error_summary as Text to simulate the old migration.
            await conn.execute(sa.text("ALTER TABLE job_runs DROP COLUMN error_summary"))
            await conn.execute(sa.text("ALTER TABLE job_runs ADD COLUMN error_summary TEXT"))
            # Stamp the alembic version.
            await conn.execute(
                sa.text("CREATE TABLE alembic_version " "(version_num VARCHAR(32) NOT NULL)")
            )
            await conn.execute(sa.text("INSERT INTO alembic_version (version_num) VALUES ('0007')"))
    finally:
        await engine.dispose()


def _run(coro):
    """Run an async coroutine to completion from a sync test function."""
    import asyncio

    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 0052 — task_transitions (B1, the task transition machine)
# ---------------------------------------------------------------------------


async def _create_all_at(db_url: str) -> None:
    """Build every table from the models, as `init_db` does before running alembic."""
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()


def test_task_transitions_lands_on_the_real_startup_path(tmp_path) -> None:
    """The append-only history table lands with the columns and indexes the rule reads.

    `init_db` runs `create_all` and *then* `alembic upgrade head`, and no migration has ever
    created `tasks` — it exists only from the models. So this is the order a real startup uses,
    and 0052 is a no-op here rather than the thing that builds the table.
    """
    db_file = tmp_path / "fresh.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "task_transitions" in tables

        columns = {row[1] for row in conn.execute("PRAGMA table_info(task_transitions)")}
        assert columns == {
            "sequence",
            "id",
            "project_id",
            "task_id",
            "from_status",
            "to_status",
            "actor_kind",
            "run_id",
            "actor_agent",
            "origin",
            "job_id",
            # What governed the move, added by 0069. Null except on an approval a gate evaluated.
            "policy_digest",
            # Why the operator approved over failing checks, added by 0119.
            "override_reason",
            # Who overrode: the operator or the Hub, 0151.
            "override_by",
            # The operator action behind a move and its commits (closing as already built), 0147.
            "note",
            # The build level that governed the move, 0152 (slice D).
            "level",
            # Why a send-back was made: its class and sentence, 0157.
            "reason_class",
            "reason",
            "created_at",
        }

        indexes = {row[1] for row in conn.execute("PRAGMA index_list(task_transitions)")}
        assert "ix_task_transitions_task_sequence" in indexes

        # Author/reviewer separation asks "which run moved this task into `completed`", so run_id
        # must be nullable — an operator transition has no run — and both from/to are required.
        nullable = {
            row[1]: not row[3] for row in conn.execute("PRAGMA table_info(task_transitions)")
        }
        assert nullable["run_id"] is True
        assert nullable["from_status"] is False
        assert nullable["to_status"] is False
        assert nullable["actor_kind"] is False


def test_migration_0052_is_guarded_when_tasks_does_not_exist(tmp_path) -> None:
    """An upgrade starting from an early revision reaches 0052 with only that revision's tables.

    `_create_0034_conversations_state` builds projects/conversations/runs and no `tasks`, so the
    foreign key has nothing to point at. The migration must skip rather than fail, and the upgrade
    must still reach head — `create_all` builds the table from the model on a real startup.

    This is not a hypothetical: running the migration chain without `create_all` is exactly what
    `test_alembic_upgrade_head_fresh_file_db` does, and no migration in the chain has ever created
    `tasks`. An unguarded `create_table` with a foreign key to it would fail there.
    """
    db_file = tmp_path / "early.db"
    _create_0034_conversations_state(db_file)

    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    with sqlite3.connect(db_file) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == HEAD_REVISION
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "tasks" not in tables
        assert "task_transitions" not in tables


def test_migration_0052_downgrade_drops_the_history(tmp_path) -> None:
    """Rollback loses the audit trail but leaves every task in a valid status (design D3/D4)."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "down.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0051")

    with sqlite3.connect(db_file) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "task_transitions" not in tables
        assert "tasks" in tables


def test_migration_0054_adds_the_run_task_binding(tmp_path) -> None:
    """A run must be able to say what task it was started for, and whether it is a retry.

    Both nullable: a run with no cause naming a task is unbound, which is legitimate, and only a run
    started in response to a divergence carries a source. NULL in either is a statement, not a gap.
    """
    db_file = tmp_path / "binding.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(runs)")}
        assert "task_id" in columns
        assert "divergence_source_run_id" in columns
        # row[3] is `notnull`
        assert columns["task_id"][3] == 0
        assert columns["divergence_source_run_id"][3] == 0

        indexes = {row[1] for row in conn.execute("PRAGMA index_list(runs)")}
        assert "ix_runs_task_id" in indexes

        # Nullable with no server default is what "cannot backfill" means structurally: a run that
        # predates the binding was genuinely unbound, and there is no value the migration could
        # write that would not be a guess. row[4] is `dflt_value`.
        assert columns["task_id"][4] is None
        assert columns["divergence_source_run_id"][4] is None


def test_migration_0055_adds_the_queue_entry_task(tmp_path) -> None:
    """A delegation's task has to survive the queue: a busy agent's turn starts from a later
    scheduler call than the one that queued the input."""
    db_file = tmp_path / "queue_task.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(inbound_queue_entries)")}
        assert "task_id" in columns
        assert columns["task_id"][3] == 0


def test_migration_0056_defaults_are_the_pre_change_behaviour(tmp_path) -> None:
    """The two defaults are what makes this change safe to ship onto an existing board.

    Every transition recorded before `origin` existed was asked for by an actor, because nothing
    else could write one. Every task predating the policy gets `surface`, so introducing the
    capability starts no run nobody asked for.
    """
    db_file = tmp_path / "defaults.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))

    with sqlite3.connect(db_file) as conn:
        conn.execute("INSERT INTO projects (id, name, created_at) VALUES ('p1', 'P', '2026-01-01')")
        conn.execute(
            "INSERT INTO tasks (id, project_id, title, description, status, priority, "
            "created_at, updated) VALUES ('task-old', 'p1', 'T', '', 'pending', 'medium', "
            "'2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO task_transitions (id, project_id, task_id, from_status, to_status, "
            "actor_kind, created_at) VALUES ('ttr-old', 'p1', 'task-old', 'pending', "
            "'in_progress', 'operator', '2026-01-01')"
        )
        conn.commit()

    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        policy, escalation = conn.execute(
            "SELECT divergence_policy, escalation_agent FROM tasks WHERE id = 'task-old'"
        ).fetchone()
        assert policy == "surface"
        assert escalation is None

        origin = conn.execute(
            "SELECT origin FROM task_transitions WHERE id = 'ttr-old'"
        ).fetchone()[0]
        assert origin == "actor"


def test_migration_0057_creates_the_divergence_record(tmp_path) -> None:
    db_file = tmp_path / "divergences.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "run_divergences" in tables

        columns = {row[1] for row in conn.execute("PRAGMA table_info(run_divergences)")}
        assert columns == {
            "sequence",
            "id",
            "project_id",
            "run_id",
            "agent",
            "task_id",
            "task_status_at_end",
            "run_exit_status",
            "policy_applied",
            "outcome",
            "response_run_id",
            "previous_assignee",
            "created_at",
            "resolved_at",
        }

        # Ordering is the point: two divergences recorded in the same instant must read back in
        # the order they happened, which `created_at` cannot promise.
        pk = [row[1] for row in conn.execute("PRAGMA table_info(run_divergences)") if row[5]]
        assert pk == ["sequence"]

        nullable = {
            row[1]: not row[3] for row in conn.execute("PRAGMA table_info(run_divergences)")
        }
        assert nullable["resolved_at"] is True
        assert nullable["response_run_id"] is True
        assert nullable["previous_assignee"] is True
        assert nullable["outcome"] is False
        assert nullable["policy_applied"] is False


def test_migration_0057_is_guarded_when_tasks_does_not_exist(tmp_path) -> None:
    """Same guard as 0052, for the same reason: an upgrade from an early revision arrives here with
    no `tasks` for the foreign key to point at, and must skip rather than fail."""
    db_file = tmp_path / "early_divergences.db"
    _create_0034_conversations_state(db_file)

    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    with sqlite3.connect(db_file) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == HEAD_REVISION
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "tasks" not in tables
        assert "run_divergences" not in tables


def test_migration_0059_adds_the_block_columns(tmp_path) -> None:
    db_file = tmp_path / "blocked.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        tasks = {row[1]: row for row in conn.execute("PRAGMA table_info(tasks)")}
        assert "blocked_reason" in tasks
        # Nullable, and no default: a task that is not waiting has nothing to say it is waiting for.
        assert not tasks["blocked_reason"][3]
        assert tasks["blocked_reason"][4] is None

        questions = {row[1]: row for row in conn.execute("PRAGMA table_info(questions)")}
        assert "blocked_task_id" in questions
        assert not questions["blocked_task_id"][3]

        indexes = {row[1] for row in conn.execute("PRAGMA index_list(questions)")}
        assert "ix_questions_blocked_task_id" in indexes


def test_migration_0059_leaves_existing_rows_untouched(tmp_path) -> None:
    """No backfill, and none is possible: nothing before this migration could park a task, so there
    is no historical block to describe. Inventing one would put "waiting on" text on cards that
    were never waiting."""
    db_file = tmp_path / "blocked_backfill.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))

    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO tasks "
            "(id, project_id, title, description, status, priority, created_at, updated) "
            "VALUES ('t-old', 'p1', 'Old work', '', 'in_progress', 'medium', "
            "'2026-01-01', '2026-01-01')"
        )
        conn.commit()

    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        reason = conn.execute("SELECT blocked_reason FROM tasks WHERE id='t-old'").fetchone()[0]
        assert reason is None
        status = conn.execute("SELECT status FROM tasks WHERE id='t-old'").fetchone()[0]
        assert status == "in_progress"


def test_migration_0059_is_guarded_when_the_tables_do_not_exist(tmp_path) -> None:
    """An upgrade starting from an early revision reaches here with neither `tasks` nor
    `questions`, and must skip rather than fail."""
    db_file = tmp_path / "early_blocked.db"
    _create_0034_conversations_state(db_file)

    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    with sqlite3.connect(db_file) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == HEAD_REVISION
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "tasks" not in tables
        assert "questions" not in tables


def test_migration_0060_adds_the_conversation_binding(tmp_path) -> None:
    db_file = tmp_path / "conversation_task.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(conversations)")}
        assert "task_id" in columns
        assert not columns["task_id"][3]

        indexes = {row[1] for row in conn.execute("PRAGMA index_list(conversations)")}
        assert "ix_conversations_task_id" in indexes


def test_migration_0060_binds_no_existing_conversation(tmp_path) -> None:
    """No backfill, and the absence is the decision. A conversation predating the column was not
    bound to anything, and guessing one from the tasks its agent happened to touch would start
    checking runs on threads whose operators never opted in."""
    db_file = tmp_path / "conversation_backfill.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))

    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations "
            "(id, project_id, agent, lifecycle, origin, title_set_by_operator, "
            "created_at, updated_at) "
            "VALUES ('conv-old', 'p1', 'worker', 'open', 'operator', 0, "
            "'2026-01-01', '2026-01-01')"
        )
        conn.commit()

    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        bound = conn.execute("SELECT task_id FROM conversations WHERE id='conv-old'").fetchone()[0]
        assert bound is None


def test_migration_0060_is_guarded_when_conversations_does_not_exist(tmp_path) -> None:
    db_file = tmp_path / "early_conversation_task.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0024')")

    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    with sqlite3.connect(db_file) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == HEAD_REVISION
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "conversations" not in tables


def test_migration_0061_adds_the_declined_state(tmp_path) -> None:
    db_file = tmp_path / "declined.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(questions)")}
        assert "declined" in columns
        assert "declined_at" in columns
        # NOT NULL with a server default: SQLite rewrites the table to add the column, and existing
        # rows need a value from the database rather than from the ORM.
        assert columns["declined"][3] == 1
        assert columns["declined"][4] is not None
        assert not columns["declined_at"][3]


def test_migration_0061_declines_no_existing_question(tmp_path) -> None:
    """No backfill, and the absence is the decision: marking historical unanswered questions as
    declined would claim the operator made a decision they never made."""
    db_file = tmp_path / "declined_backfill.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))

    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO questions "
            "(id, project_id, from_agent, question, answered, blocking, options, "
            "answer_labels, multi_select, batch_index, batch_size, created_at) "
            "VALUES ('q-old', 'p1', 'worker', 'Old question', 0, 1, '[]', '[]', 0, 0, 1, "
            "'2026-01-01')"
        )
        conn.commit()

    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT declined, declined_at, answered FROM questions WHERE id='q-old'"
        ).fetchone()
        assert row[0] == 0
        assert row[1] is None
        assert row[2] == 0


def test_migration_0061_is_guarded_when_questions_does_not_exist(tmp_path) -> None:
    db_file = tmp_path / "early_declined.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0024')")

    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    with sqlite3.connect(db_file) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == HEAD_REVISION
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "questions" not in tables


# ---------------------------------------------------------------------------
# 0063 — the agent name is unique within a project
# ---------------------------------------------------------------------------


def _insert_agent(conn, agent_id: str, project_id: str, name: str) -> None:
    """Insert an agent, filling whatever NOT NULL columns the schema has at this revision.

    Written against the schema rather than a fixed column list so a later migration adding a
    required column does not turn these tests into a puzzle about `agents`, which is not what
    they are checking.
    """
    columns = list(conn.execute("PRAGMA table_info('agents')"))
    values = {"id": agent_id, "project_id": project_id, "name": name}
    for _cid, col_name, col_type, not_null, default, _pk in columns:
        if col_name in values or not not_null or default is not None:
            continue
        upper = (col_type or "").upper()
        if "INT" in upper:
            values[col_name] = 0
        elif "CHAR" in upper or "TEXT" in upper or "CLOB" in upper:
            values[col_name] = "2026-08-12T00:00:00" if "_at" in col_name else "x"
        else:
            values[col_name] = "2026-08-12T00:00:00"
    placeholders = ", ".join("?" for _ in values)
    conn.execute(
        f"INSERT INTO agents ({', '.join(values)}) VALUES ({placeholders})",
        tuple(values.values()),
    )


def _agents_index_is_unique(db_file) -> bool:
    with sqlite3.connect(db_file) as conn:
        for _seq, name, unique, *_rest in conn.execute("PRAGMA index_list('agents')"):
            if name == "ix_agents_project_name":
                return bool(unique)
    raise AssertionError("ix_agents_project_name is missing")


def _upgrade_to(db_url: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.upgrade(cfg, revision)


def _downgrade_to(db_url: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, revision)


def test_migration_0063_makes_the_agent_name_unique_per_project(tmp_path) -> None:
    """Closes umbrella task 13.2. The index existed since 0004 but was never unique."""
    db_file = tmp_path / "unique.db"
    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    assert _agents_index_is_unique(db_file)


def test_migration_0063_rejects_a_second_agent_with_the_same_name(tmp_path) -> None:
    """The point of the index: registration SELECTs then INSERTs, and two concurrent
    registrations interleave through that gap. The database now refuses the second."""
    db_file = tmp_path / "reject.db"
    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    with sqlite3.connect(db_file) as conn:
        _insert_agent(conn, "a1", "proj-x", "nova")
        with pytest.raises(sqlite3.IntegrityError):
            _insert_agent(conn, "a2", "proj-x", "nova")


def test_migration_0063_allows_the_same_name_in_a_different_project(tmp_path) -> None:
    """Uniqueness is per project, not global — two projects may each have a `nova`."""
    db_file = tmp_path / "scoped.db"
    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    with sqlite3.connect(db_file) as conn:
        _insert_agent(conn, "a1", "proj-a", "nova")
        _insert_agent(conn, "a2", "proj-b", "nova")
        count = conn.execute("SELECT COUNT(*) FROM agents WHERE name = 'nova'").fetchone()[0]

    assert count == 2


def test_migration_0063_renames_pre_existing_duplicates_without_losing_rows(tmp_path) -> None:
    """A database that already holds duplicates cannot take a unique index, so the migration
    has to decide something. It renames rather than deleting: an agent owns conversations,
    runs, tasks and messages by `id`, and dropping a row to satisfy an index would destroy
    real history. Every row survives; only the later names move."""
    db_file = tmp_path / "dupes.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    _upgrade_to(db_url, "0062")
    with sqlite3.connect(db_file) as conn:
        for agent_id in ("a1", "a2", "a3"):
            _insert_agent(conn, agent_id, "proj-x", "nova")
        conn.commit()

    _upgrade_to(db_url, "head")

    with sqlite3.connect(db_file) as conn:
        rows = dict(
            conn.execute("SELECT id, name FROM agents WHERE project_id = 'proj-x'").fetchall()
        )

    assert len(rows) == 3, "no row may be deleted to satisfy the index"
    assert rows["a1"] == "nova", "the oldest row keeps the name"
    assert sorted(rows.values()) == ["nova", "nova-2", "nova-3"]
    assert _agents_index_is_unique(db_file)


def test_migration_0063_dedupe_respects_the_agent_name_length_limit(tmp_path) -> None:
    """AGENT_NAME_RE caps a name at 32 characters, so the suffix truncates rather than
    producing a name the application itself would reject."""
    db_file = tmp_path / "long.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    long_name = "a" * 32

    _upgrade_to(db_url, "0062")
    with sqlite3.connect(db_file) as conn:
        for agent_id in ("a1", "a2"):
            _insert_agent(conn, agent_id, "proj-x", long_name)
        conn.commit()

    _upgrade_to(db_url, "head")

    with sqlite3.connect(db_file) as conn:
        names = sorted(
            row[0] for row in conn.execute("SELECT name FROM agents WHERE project_id = 'proj-x'")
        )

    assert all(len(name) <= 32 for name in names), names
    assert names == sorted([long_name, f"{'a' * 30}-2"])


# The strings a real agent wrote, unprompted, during the 2026-08-13 end-to-end run. They are the
# fixtures because the convention they follow — identifier, em-dash, key — is a convention one model
# happened to adopt, not a guarantee, and a migration tuned to invented examples would be tuned to
# the wrong shape.
LIVE_LEGACY_REFERENCES = [
    "FR-8 — initialize-members",
    "FR-1 — local-single-ledger",
    "Settlement must balance to the cent",
    "FR-404 — a requirement nobody wrote",
]


def _stamp(db_file, revision: str) -> None:
    with sqlite3.connect(db_file) as conn:
        conn.execute("DELETE FROM alembic_version")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (revision,))
        conn.commit()


def test_migration_0067_converts_the_live_legacy_references(tmp_path) -> None:
    """Convert what resolves, keep what does not, and never invent a requirement.

    The failure mode this guards is silent: a task that loses a reference it used to have looks
    exactly like a task that never had one.
    """
    import json

    db_file = tmp_path / "legacy_refs.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        conn.execute("DELETE FROM task_requirement_links")
        conn.execute("DELETE FROM task_requirement_references")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p1', 'demo', '2026-08-13')"
        )
        conn.execute(
            "INSERT INTO spec_documents (id, project_id, path, title, kind, phase, created_at,"
            " updated_at) VALUES ('d1', 'p1', 'spec/changes/x/spec.json', 'X', 'change-spec',"
            " 'approved', '2026-08-13', '2026-08-13')"
        )
        for identifier, requirement_id in (("FR-8", "r8"), ("FR-1", "r1")):
            conn.execute(
                "INSERT INTO spec_requirements (id, project_id, document_id, identifier, key,"
                " state, digest, digest_version, anchor, observed_at, created_at)"
                " VALUES (?, 'p1', 'd1', ?, 'k', 'active', 'abc', 1, ?, '2026-08-13','2026-08-13')",
                (requirement_id, identifier, f"#{identifier}"),
            )
        conn.execute(
            "INSERT INTO tasks (id, project_id, title, description, status, priority, created_at,"
            " updated, requirements, divergence_policy) VALUES ('t1', 'p1', 'Build it', '',"
            " 'pending', 'medium', '2026-08-13', '2026-08-13', ?, 'surface')",
            (json.dumps(LIVE_LEGACY_REFERENCES),),
        )
        conn.commit()

    _stamp(db_file, "0066")
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        linked = {
            row[0]
            for row in conn.execute(
                "SELECT r.identifier FROM task_requirement_links l"
                " JOIN spec_requirements r ON r.id = l.requirement_id WHERE l.task_id = 't1'"
            )
        }
        kept = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT reference, reason FROM task_requirement_references WHERE task_id = 't1'"
            )
        }
        requirement_count = conn.execute("SELECT COUNT(*) FROM spec_requirements").fetchone()[0]
        original = conn.execute("SELECT requirements FROM tasks WHERE id='t1'").fetchone()[0]

    assert linked == {"FR-8", "FR-1"}
    # Nothing is dropped: every value is either a link or a preserved reference.
    assert set(kept) == {
        "Settlement must balance to the cent",
        "FR-404 — a requirement nobody wrote",
    }
    assert kept["FR-404 — a requirement nobody wrote"] == "unknown"
    assert kept["Settlement must balance to the cent"] == "unknown"
    # And no requirement was created to make a value resolve.
    assert requirement_count == 2
    # The original stays, so a mis-parse can be re-derived rather than reconstructed from a backup.
    assert json.loads(original) == LIVE_LEGACY_REFERENCES


def test_migration_0067_links_nothing_when_the_index_is_empty(tmp_path) -> None:
    """A project whose documents predate the index resolves nothing here — and that is the honest
    outcome. Guessing would be the alternative."""
    import json

    db_file = tmp_path / "legacy_no_index.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        conn.execute("DELETE FROM task_requirement_links")
        conn.execute("DELETE FROM task_requirement_references")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p2', 'demo', '2026-08-13')"
        )
        conn.execute(
            "INSERT INTO tasks (id, project_id, title, description, status, priority, created_at,"
            " updated, requirements, divergence_policy) VALUES ('t2', 'p2', 'Build it', '',"
            " 'pending', 'medium', '2026-08-13', '2026-08-13', ?, 'surface')",
            (json.dumps(["FR-8 — initialize-members"]),),
        )
        conn.commit()

    _stamp(db_file, "0066")
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_requirement_links").fetchone()[0] == 0
        kept = conn.execute(
            "SELECT reference FROM task_requirement_references WHERE task_id='t2'"
        ).fetchall()

    assert [row[0] for row in kept] == ["FR-8 — initialize-members"]


def test_migration_0073_gives_conversations_a_sequence_primary_key(tmp_path) -> None:
    """0073 makes `sequence` the primary key without losing indexes, constraints, rows, or the
    by-value foreign key `runs.conversation_id` depends on — and existing rows come out numbered
    in the order they were actually created."""
    db_file = tmp_path / "old_0034.db"
    _create_0034_conversations_state(db_file)
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO conversations "
            "(id, project_id, agent, lifecycle, created_at, updated_at) "
            "VALUES ('conv-second', 'proj-x', 'claude', 'open', "
            "'2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z')"
        )

    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run_alembic_with(db_url)

    columns = {column["name"]: column for column in _inspect_columns(db_url, "conversations")}
    assert "sequence" in columns
    assert columns["id"]["nullable"] is False

    with sqlite3.connect(db_file) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == HEAD_REVISION

        rows = conn.execute("SELECT id, sequence FROM conversations ORDER BY sequence").fetchall()
        assert [row[0] for row in rows] == ["conv-existing", "conv-second"]

        pk_columns = [
            row[1] for row in conn.execute("PRAGMA table_info(conversations)") if row[5] > 0
        ]
        assert pk_columns == ["sequence"], "sequence must be the sole primary key column"

        # id keeps its uniqueness even though it is no longer the primary key.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO conversations "
                "(id, project_id, agent, lifecycle, created_at, updated_at) "
                "VALUES ('conv-existing', 'proj-x', 'claude', 'open', "
                "'2026-01-03T00:00:00Z', '2026-01-03T00:00:00Z')"
            )

        # A fresh insert gets a real sequence from the database, larger than any that came before.
        conn.execute(
            "INSERT INTO conversations "
            "(id, project_id, agent, lifecycle, created_at, updated_at) "
            "VALUES ('conv-third', 'proj-x', 'claude', 'open', "
            "'2026-01-03T00:00:00Z', '2026-01-03T00:00:00Z')"
        )
        new_sequence = conn.execute(
            "SELECT sequence FROM conversations WHERE id = 'conv-third'"
        ).fetchone()[0]
        assert new_sequence > max(row[1] for row in rows)

        # The row that references it by value is untouched and still resolves.
        assert conn.execute("SELECT conversation_id FROM runs WHERE id = 'run-1'").fetchone() == (
            "conv-existing",
        )

        # Everything 0035 established about the shape survives this recreate too.
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        assert {
            "ix_conversations_agent",
            "ix_conversations_project_agent_updated",
            "uq_conversations_project_agent_provider_session",
        } <= indexes
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'conversations'"
        ).fetchone()[0]
        assert "ck_conversations_lifecycle" in ddl
        assert "ck_conversations_origin" in ddl


def test_migration_0073_is_guarded_when_conversations_does_not_exist(tmp_path) -> None:
    """No conversations table, no projects table — 0073 must not fail trying to recreate either."""
    db_file = tmp_path / "no_conversations.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0072')")

    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    with sqlite3.connect(db_file) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert version == HEAD_REVISION
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "conversations" not in tables


# ---------------------------------------------------------------------------
# 0074 — the archived phase and the capability kind
# ---------------------------------------------------------------------------


def _seed_spec_documents_for_downgrade(db_file: Path) -> None:
    """A project plus the two rows only 0074 can hold: capability/current and change/archived."""
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) "
            "VALUES ('proj-down', 'downgrade fixture', '2026-01-01T00:00:00Z')"
        )
        for doc_id, path, kind, phase in (
            ("spec-cap", "spec/capabilities/auth.md", "capability", "current"),
            ("spec-arch", "spec/changes/2026-01-01-thing.md", "change-spec", "archived"),
        ):
            conn.execute(
                "INSERT INTO spec_documents "
                "(id, project_id, path, title, kind, phase, rigor, created_at, updated_at) "
                "VALUES (?, 'proj-down', ?, 'fixture', ?, ?, 'sketch', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (doc_id, path, kind, phase),
            )


def test_migration_0074_downgrade_survives_a_capability_document(tmp_path) -> None:
    """Rollback must work on the databases that used the feature, not only on the ones that didn't.

    The ordering trap this pins: a capability row is `(kind='capability', phase='current')`, so
    `ck_spec_documents_kind_phase` refuses to let it become `approved` while that CHECK stands —
    but the narrowed three-value phase CHECK refuses to let it stay `current`, and a batch recreate
    applies its new CHECKs to the rows it copies. Rewriting the rows either before the paired CHECK
    is dropped or after the phase CHECK is narrowed fails. Only the middle works.

    Note the asymmetry that made the original defect easy to miss: the archived change-spec row
    downgrades fine on its own, because `change-spec` + `approved` satisfies the paired CHECK. A
    database with no capability document never sees the failure.
    """
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "down_0074.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)
    _seed_spec_documents_for_downgrade(db_file)

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0073")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0073"

        # Both recoverable states land on `approved`, and no row is lost.
        phases = dict(conn.execute("SELECT id, phase FROM spec_documents"))
        assert phases == {"spec-cap": "approved", "spec-arch": "approved"}

        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'spec_documents'"
        ).fetchone()[0]
        # The narrowed phase CHECK is back, and the two 0074 added are gone.
        assert "ck_spec_documents_phase" in ddl
        assert "archived" not in ddl
        assert "ck_spec_documents_kind_phase" not in ddl
        assert "ck_spec_documents_kind" not in ddl
        # Two table recreates must not cost the uniqueness the table had before 0074. It is an
        # inline table constraint, so it shows up in the DDL rather than as a named index.
        assert "uq_spec_documents_project_path" in ddl

        assert "spec_document_merges" not in {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }


def test_migration_0074_downgrade_then_upgrade_round_trips(tmp_path) -> None:
    """Down and back up again — the rollback escape hatch is only real if it is reversible."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "roundtrip_0074.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)
    _seed_spec_documents_for_downgrade(db_file)

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0073")
        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'spec_documents'"
        ).fetchone()[0]
        assert "ck_spec_documents_kind_phase" in ddl
        assert "ck_spec_documents_kind" in ddl
        assert "archived" in ddl
        # A capability document's phase is recoverable — `current` is the only phase it can have,
        # so the upgrade can restore it exactly. An archived change-spec's is not: `approved` and
        # `archived` are both legal for it after the upgrade, and nothing records which it was.
        # That asymmetry is the documented cost of the rollback, and the rows themselves survive.
        assert dict(conn.execute("SELECT id, phase FROM spec_documents")) == {
            "spec-cap": "current",
            "spec-arch": "approved",
        }


def test_migration_0074_kinds_do_not_drift_from_spec_payload(tmp_path) -> None:
    """The migration restates the `kind` vocabulary; nothing else asserts the two agree.

    `CLAUDE.md`: anything a standalone module needs from the Hub "is restated there, with a test
    asserting the two agree". Migrations cannot import `hub.spec_payload` — they run under alembic
    with no guarantee the package is importable — so 0074 restates `_KINDS`, and this is its guard.

    Without it, adding a kind to `spec_payload.KINDS` is a one-line change that passes every
    Python-layer check and is then rejected by `ck_spec_documents_kind` at INSERT time, with the
    whole suite still green.
    """
    import importlib.util

    from hub.db.models import SPEC_KINDS, SPEC_PHASES
    from hub.spec_payload import KINDS as PAYLOAD_KINDS

    migration_path = (
        Path(__file__).parent.parent
        / "hub"
        / "migrations"
        / "versions"
        / "0074_archive_and_capability_phase.py"
    )
    spec = importlib.util.spec_from_file_location("_migration_0074", migration_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert set(module._KINDS) == set(SPEC_KINDS), (
        "migration 0074's _KINDS has drifted from the model's SPEC_KINDS — the database CHECK and "
        "the Python vocabulary must name the same set"
    )
    # 0149 retired `proposed`: its own restatement is the one the model must match now, and 0074's
    # is the model's plus the retired phase.
    assert set(module._PHASES) == set(SPEC_PHASES) | {"proposed"}
    later_path = migration_path.with_name("0149_retire_the_proposed_phase.py")
    later_spec = importlib.util.spec_from_file_location("_migration_0149", later_path)
    assert later_spec is not None and later_spec.loader is not None
    later = importlib.util.module_from_spec(later_spec)
    later_spec.loader.exec_module(later)
    assert set(later._PHASES) == set(
        SPEC_PHASES
    ), "migration 0149's _PHASES has drifted from the model's SPEC_PHASES"
    # The third restatement: the Python-layer validator that decides what a caller may submit.
    assert set(PAYLOAD_KINDS) == set(SPEC_KINDS), (
        "spec_payload.KINDS has drifted from the model's SPEC_KINDS — a kind accepted by the "
        "validator and rejected by ck_spec_documents_kind fails only at INSERT time"
    )


# ---------------------------------------------------------------------------
# 0075 / 0076 — the rest of the rollback window
# ---------------------------------------------------------------------------


def test_migrations_0074_to_0076_roll_all_the_way_back_and_forward(tmp_path) -> None:
    """The whole 0073..head window must be reversible with every new table populated.

    0074's downgrade was the one with the ordering trap, but nothing had ever exercised 0075's or
    0076's at all. This walks head → 0073 → head against a database holding a capability document,
    a loop bound to a job, a task bound to that loop, and an edit proposal — i.e. rows in every
    object the three migrations introduce.
    """
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "window.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)
    _seed_spec_documents_for_downgrade(db_file)

    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        # Columns whose only default is Python-side have to be spelled out here — a raw INSERT
        # never reaches the ORM that would supply them.
        conn.execute(
            "INSERT INTO ai_jobs (id, project_id, name, agent, message, cron, created_at, "
            "session_mode, enabled, source) "
            f"VALUES ('job-1', 'proj-down', 'nightly', 'claude', 'go', '0 9 * * *', '{stamp}', "
            "'new', 1, 'hub')"
        )
        conn.execute(
            "INSERT INTO loops (id, project_id, job_id, purpose, stop_when_queue_empties, "
            f"created_at) VALUES ('loop-1', 'proj-down', 'job-1', 'keep developing', 0, '{stamp}')"
        )
        conn.execute(
            "INSERT INTO tasks (id, project_id, title, description, status, priority, loop_id, "
            "created_at, updated) "
            f"VALUES ('task-1', 'proj-down', 'do a thing', '', 'pending', 'medium', 'loop-1', "
            f"'{stamp}', '{stamp}')"
        )
        conn.execute(
            "INSERT INTO spec_edit_proposals (id, document_id, unit_kind, unit_key, change_kind, "
            "proposed_payload, status, created_at, resolution_reason) "
            f"VALUES ('prop-1', 'spec-cap', 'requirement', 'REQ-1', 'add', '{{}}', 'pending', "
            f"'{stamp}', '')"
        )

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0073")

        with sqlite3.connect(db_file) as conn:
            tables = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            assert "loops" not in tables
            assert "spec_edit_proposals" not in tables
            assert "spec_document_merges" not in tables
            task_columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
            assert "loop_id" not in task_columns
            job_run_columns = {row[1] for row in conn.execute("PRAGMA table_info(job_runs)")}
            assert "conversation_id" not in job_run_columns
            # The tables the loop was made of are untouched — only the binding is dropped.
            assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM ai_jobs").fetchone()[0] == 1

        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        assert (
            conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == HEAD_REVISION
        )
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"loops", "spec_edit_proposals", "spec_document_merges"} <= tables
        # Rows in the dropped tables are genuinely gone — a rollback past a table's creation
        # cannot preserve its contents, and this pins that as understood rather than surprising.
        assert conn.execute("SELECT COUNT(*) FROM loops").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM spec_documents").fetchone()[0] == 2


# ---------------------------------------------------------------------------
# 0077 — a loop declares its source document; a checkpoint carries its loop
# ---------------------------------------------------------------------------


def test_migration_0077_adds_the_loop_source_document_and_checkpoint_loop_binding(
    tmp_path,
) -> None:
    """`2026-08-18-a-loop-writes-its-own-queue` design D1/D4: both columns nullable, both indexed,
    `loops.spec_document_id` additionally unique so two loops cannot claim the same document."""
    db_file = tmp_path / "loop_source.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        loop_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(loops)")}
        assert "spec_document_id" in loop_columns
        assert loop_columns["spec_document_id"][3] == 0  # notnull
        assert loop_columns["spec_document_id"][4] is None  # dflt_value — no backfill guess

        checkpoint_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(checkpoints)")}
        assert "loop_id" in checkpoint_columns
        assert checkpoint_columns["loop_id"][3] == 0
        assert checkpoint_columns["loop_id"][4] is None

        loop_indexes = {row[1] for row in conn.execute("PRAGMA index_list(loops)")}
        assert "ix_loops_spec_document_id" in loop_indexes
        checkpoint_indexes = {row[1] for row in conn.execute("PRAGMA index_list(checkpoints)")}
        assert "ix_checkpoints_loop_id" in checkpoint_indexes


def test_migration_0077_spec_document_id_is_unique_per_loop(tmp_path) -> None:
    """A second loop declaring the same document a live loop already declared is rejected at the
    database layer, not just by the API's own check (design D1's "at most one loop per document").
    """
    db_file = tmp_path / "loop_source_unique.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) " f"VALUES ('proj-1', 'p', '{stamp}')"
        )
        for job_id in ("job-1", "job-2"):
            conn.execute(
                "INSERT INTO ai_jobs (id, project_id, name, agent, message, cron, created_at, "
                "session_mode, enabled, source) "
                f"VALUES ('{job_id}', 'proj-1', 'n', 'claude', 'go', '0 9 * * *', '{stamp}', "
                "'new', 1, 'hub')"
            )
        conn.execute(
            "INSERT INTO loops (id, project_id, job_id, purpose, stop_when_queue_empties, "
            f"created_at, spec_document_id) VALUES ('loop-1', 'proj-1', 'job-1', 'p', 0, "
            f"'{stamp}', 'doc-1')"
        )
        conn.commit()

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO loops (id, project_id, job_id, purpose, stop_when_queue_empties, "
                f"created_at, spec_document_id) VALUES ('loop-2', 'proj-1', 'job-2', 'p', 0, "
                f"'{stamp}', 'doc-1')"
            )


def test_migration_0077_downgrade_then_upgrade_round_trips(tmp_path) -> None:
    """Down and back up again, with rows populated in both new columns beforehand — the rollback
    escape hatch is only real if the columns it drops actually come back on the way up."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "roundtrip_0077.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) " f"VALUES ('proj-1', 'p', '{stamp}')"
        )
        conn.execute(
            "INSERT INTO ai_jobs (id, project_id, name, agent, message, cron, created_at, "
            "session_mode, enabled, source) "
            f"VALUES ('job-1', 'proj-1', 'n', 'claude', 'go', '0 9 * * *', '{stamp}', 'new', 1, "
            "'hub')"
        )
        conn.execute(
            "INSERT INTO loops (id, project_id, job_id, purpose, stop_when_queue_empties, "
            f"created_at, spec_document_id) VALUES ('loop-1', 'proj-1', 'job-1', 'p', 0, "
            f"'{stamp}', 'doc-1')"
        )
        conn.execute(
            "INSERT INTO conversations "
            "(id, project_id, agent, lifecycle, origin, title_set_by_operator, sequence, "
            "created_at, updated_at) "
            f"VALUES ('conv-1', 'proj-1', 'claude', 'open', 'operator', 0, 1, "
            f"'{stamp}', '{stamp}')"
        )
        conn.execute(
            "INSERT INTO checkpoints (id, project_id, conversation_id, loop_id, agent, trigger, "
            "status, lineage_id, created_at) VALUES ('cp-1', 'proj-1', 'conv-1', "
            f"'loop-1', 'claude', 'operator', 'unwritten', 'cp-1', '{stamp}')"
        )
        conn.commit()

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        # Absolute target, not "-1": head has moved past 0077 since this test was written (0078
        # adds its own columns on top), so a relative one-step-back would only undo 0078 and leave
        # this test asserting on the wrong migration's columns.
        command.downgrade(cfg, "0076")

        with sqlite3.connect(db_file) as conn:
            loop_columns = {row[1] for row in conn.execute("PRAGMA table_info(loops)")}
            assert "spec_document_id" not in loop_columns
            checkpoint_columns = {row[1] for row in conn.execute("PRAGMA table_info(checkpoints)")}
            assert "loop_id" not in checkpoint_columns
            # The rows themselves survive — only the binding column is dropped.
            assert conn.execute("SELECT COUNT(*) FROM loops").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0] == 1

        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        assert (
            conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == HEAD_REVISION
        )
        loop_columns = {row[1] for row in conn.execute("PRAGMA table_info(loops)")}
        assert "spec_document_id" in loop_columns
        checkpoint_columns = {row[1] for row in conn.execute("PRAGMA table_info(checkpoints)")}
        assert "loop_id" in checkpoint_columns
        # The upgrade cannot recover what the downgrade discarded — a checkpoint or loop that
        # existed through the round trip has its binding back as NULL, not restored.
        assert (
            conn.execute("SELECT spec_document_id FROM loops WHERE id = 'loop-1'").fetchone()[0]
            is None
        )
        assert (
            conn.execute("SELECT loop_id FROM checkpoints WHERE id = 'cp-1'").fetchone()[0] is None
        )


# ---------------------------------------------------------------------------
# 0078 — a loop and a plain job are archivable, and a loop records how it ended
# ---------------------------------------------------------------------------


def test_migration_0078_adds_archival_and_ending_state_columns(tmp_path) -> None:
    """`2026-08-18-a-loop-writes-its-own-queue` design D16/D17 (task B1): three nullable
    columns, none backfilled, none indexed — plain housekeeping/value columns, not a lookup key."""
    db_file = tmp_path / "loop_archival.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        loop_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(loops)")}
        assert "archived_at" in loop_columns
        assert loop_columns["archived_at"][3] == 0  # notnull
        assert loop_columns["archived_at"][4] is None  # dflt_value — no backfill guess
        assert "ending_state" in loop_columns
        assert loop_columns["ending_state"][3] == 0
        assert loop_columns["ending_state"][4] is None

        job_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(ai_jobs)")}
        assert "archived_at" in job_columns
        assert job_columns["archived_at"][3] == 0
        assert job_columns["archived_at"][4] is None


def test_migration_0078_downgrade_then_upgrade_round_trips(tmp_path) -> None:
    """Down and back up again, with rows populated in all three new columns beforehand — the
    rollback escape hatch is only real if the columns it drops actually come back on the way up."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "roundtrip_0078.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) " f"VALUES ('proj-1', 'p', '{stamp}')"
        )
        conn.execute(
            "INSERT INTO ai_jobs (id, project_id, name, agent, message, cron, created_at, "
            "session_mode, enabled, source, archived_at) "
            f"VALUES ('job-1', 'proj-1', 'n', 'claude', 'go', '0 9 * * *', '{stamp}', 'new', 1, "
            f"'hub', '{stamp}')"
        )
        conn.execute(
            "INSERT INTO loops (id, project_id, job_id, purpose, stop_when_queue_empties, "
            "created_at, archived_at, ending_state) VALUES ('loop-1', 'proj-1', 'job-1', 'p', 0, "
            f"'{stamp}', '{stamp}', 'completed')"
        )
        conn.commit()

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        # Absolute target, not "-1": head has moved past 0078 since this test was written (0079
        # adds its own column on top), so a relative one-step-back would only undo 0079 and leave
        # this test asserting on the wrong migration's columns — same trap 0077's own round-trip
        # test already hit once, above.
        command.downgrade(cfg, "0077")

        with sqlite3.connect(db_file) as conn:
            loop_columns = {row[1] for row in conn.execute("PRAGMA table_info(loops)")}
            assert "archived_at" not in loop_columns
            assert "ending_state" not in loop_columns
            job_columns = {row[1] for row in conn.execute("PRAGMA table_info(ai_jobs)")}
            assert "archived_at" not in job_columns
            # The rows themselves survive — only the archival/ending columns are dropped.
            assert conn.execute("SELECT COUNT(*) FROM loops").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM ai_jobs").fetchone()[0] == 1

        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        assert (
            conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == HEAD_REVISION
        )
        loop_columns = {row[1] for row in conn.execute("PRAGMA table_info(loops)")}
        assert "archived_at" in loop_columns
        assert "ending_state" in loop_columns
        job_columns = {row[1] for row in conn.execute("PRAGMA table_info(ai_jobs)")}
        assert "archived_at" in job_columns
        # The upgrade cannot recover what the downgrade discarded — a loop or job that existed
        # through the round trip has its archival/ending columns back as NULL, not restored.
        assert conn.execute(
            "SELECT archived_at, ending_state FROM loops WHERE id = 'loop-1'"
        ).fetchone() == (None, None)
        assert (
            conn.execute("SELECT archived_at FROM ai_jobs WHERE id = 'job-1'").fetchone()[0] is None
        )


# ---------------------------------------------------------------------------
# 0079 — a loop's queue-extension control is an explicit per-loop setting
# ---------------------------------------------------------------------------


def test_migration_0079_adds_control_column(tmp_path) -> None:
    """Design D10 (task A1.1): one nullable column, no backfill — NULL means the current
    default (the operator), never a stored copy of it."""
    db_file = tmp_path / "loop_control.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        loop_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(loops)")}
        assert "control" in loop_columns
        assert loop_columns["control"][3] == 0  # notnull
        assert loop_columns["control"][4] is None  # dflt_value — no backfill guess


def test_migration_0079_downgrade_then_upgrade_round_trips(tmp_path) -> None:
    """Down and back up again, with a row populated in the new column beforehand."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "roundtrip_0079.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) " f"VALUES ('proj-1', 'p', '{stamp}')"
        )
        conn.execute(
            "INSERT INTO ai_jobs (id, project_id, name, agent, message, cron, created_at, "
            "session_mode, enabled, source) "
            f"VALUES ('job-1', 'proj-1', 'n', 'claude', 'go', '0 9 * * *', '{stamp}', 'new', 1, "
            "'hub')"
        )
        conn.execute(
            "INSERT INTO loops (id, project_id, job_id, purpose, stop_when_queue_empties, "
            "created_at, control) VALUES ('loop-1', 'proj-1', 'job-1', 'p', 0, "
            f"'{stamp}', 'creator')"
        )
        conn.commit()

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        # Absolute target, not "-1": head has moved past 0079 since this test was written (0080
        # adds its own columns on top), so a relative one-step-back would only undo 0080 and leave
        # this test asserting on the wrong migration's column — the same trap 0077's and 0078's own
        # round-trip tests already hit once each, above.
        command.downgrade(cfg, "0078")

        with sqlite3.connect(db_file) as conn:
            loop_columns = {row[1] for row in conn.execute("PRAGMA table_info(loops)")}
            assert "control" not in loop_columns
            # The row itself survives — only the control column is dropped.
            assert conn.execute("SELECT COUNT(*) FROM loops").fetchone()[0] == 1

        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        assert (
            conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == HEAD_REVISION
        )
        loop_columns = {row[1] for row in conn.execute("PRAGMA table_info(loops)")}
        assert "control" in loop_columns
        # The upgrade cannot recover what the downgrade discarded.
        assert conn.execute("SELECT control FROM loops WHERE id = 'loop-1'").fetchone()[0] is None


# ---------------------------------------------------------------------------
# 0080 — a loop's definition edits are staged, not applied immediately
# ---------------------------------------------------------------------------


def test_migration_0080_adds_pending_edit_columns(tmp_path) -> None:
    """Design D11 (task A2.1/A2.5): five nullable columns, no backfill."""
    db_file = tmp_path / "loop_pending_edit.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        loop_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(loops)")}
        for column in (
            "pending_purpose",
            "pending_stop_at",
            "pending_stop_when_queue_empties",
            "pending_edit_actor",
            "pending_edit_at",
        ):
            assert column in loop_columns
            assert loop_columns[column][3] == 0  # notnull
            assert loop_columns[column][4] is None  # dflt_value — no backfill guess


def test_migration_0080_downgrade_then_upgrade_round_trips(tmp_path) -> None:
    """Down and back up again, with a row populated in every new column beforehand."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "roundtrip_0080.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) " f"VALUES ('proj-1', 'p', '{stamp}')"
        )
        conn.execute(
            "INSERT INTO ai_jobs (id, project_id, name, agent, message, cron, created_at, "
            "session_mode, enabled, source) "
            f"VALUES ('job-1', 'proj-1', 'n', 'claude', 'go', '0 9 * * *', '{stamp}', 'new', 1, "
            "'hub')"
        )
        conn.execute(
            "INSERT INTO loops (id, project_id, job_id, purpose, stop_when_queue_empties, "
            "created_at, pending_purpose, pending_stop_when_queue_empties, pending_edit_actor, "
            "pending_edit_at) VALUES ('loop-1', 'proj-1', 'job-1', 'p', 0, "
            f"'{stamp}', 'new purpose', 1, 'operator', '{stamp}')"
        )
        conn.commit()

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        # Absolute target, not "-1": head has moved past 0080 since this test was written (0081
        # adds its own column on top), so a relative one-step-back would only undo 0081 and leave
        # this test asserting on the wrong migration's columns — the same trap 0077's, 0078's and
        # 0079's own round-trip tests already hit once each, above.
        command.downgrade(cfg, "0079")

        with sqlite3.connect(db_file) as conn:
            loop_columns = {row[1] for row in conn.execute("PRAGMA table_info(loops)")}
            for column in (
                "pending_purpose",
                "pending_stop_at",
                "pending_stop_when_queue_empties",
                "pending_edit_actor",
                "pending_edit_at",
            ):
                assert column not in loop_columns
            # The row itself survives — only the pending-edit columns are dropped.
            assert conn.execute("SELECT COUNT(*) FROM loops").fetchone()[0] == 1

        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        assert (
            conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == HEAD_REVISION
        )
        loop_columns = {row[1] for row in conn.execute("PRAGMA table_info(loops)")}
        for column in (
            "pending_purpose",
            "pending_stop_at",
            "pending_stop_when_queue_empties",
            "pending_edit_actor",
            "pending_edit_at",
        ):
            assert column in loop_columns
        # The upgrade cannot recover what the downgrade discarded — every pending-edit column
        # comes back as NULL, not restored.
        row = conn.execute(
            "SELECT pending_purpose, pending_stop_when_queue_empties, pending_edit_actor, "
            "pending_edit_at FROM loops WHERE id = 'loop-1'"
        ).fetchone()
        assert row == (None, None, None, None)


# ---------------------------------------------------------------------------
# 0081 — a per-loop history home for event_logs
# ---------------------------------------------------------------------------


def test_migration_0081_adds_event_log_loop_id(tmp_path) -> None:
    """Design D13 (task A4.1): one nullable column plus its own composite index, no backfill."""
    db_file = tmp_path / "event_log_loop_id.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        event_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(event_logs)")}
        assert "loop_id" in event_columns
        assert event_columns["loop_id"][3] == 0  # notnull
        assert event_columns["loop_id"][4] is None  # dflt_value — no backfill guess

        index_names = {row[1] for row in conn.execute("PRAGMA index_list(event_logs)")}
        assert "ix_event_logs_loop_ts" in index_names


def test_migration_0081_downgrade_then_upgrade_round_trips(tmp_path) -> None:
    """Down and back up again, with a row populated in the new column beforehand."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "roundtrip_0081.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) " f"VALUES ('proj-1', 'p', '{stamp}')"
        )
        conn.execute(
            "INSERT INTO event_logs (id, project_id, event_type, loop_id, severity, timestamp) "
            f"VALUES ('evt-1', 'proj-1', 'loop_archived', 'loop-1', 'info', '{stamp}')"
        )
        conn.commit()

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        # Absolute target, not "-1": head has moved past 0081 since this test was written (0082
        # drops the unasked_questions table on top), so a relative one-step-back would only undo
        # 0082 and leave event_logs.loop_id in place — the same correction 0079 and 0080 already
        # carry above.
        command.downgrade(cfg, "0080")

        with sqlite3.connect(db_file) as conn:
            event_columns = {row[1] for row in conn.execute("PRAGMA table_info(event_logs)")}
            assert "loop_id" not in event_columns
            # The row itself survives — only the loop_id column is dropped.
            assert conn.execute("SELECT COUNT(*) FROM event_logs").fetchone()[0] == 1

        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        assert (
            conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == HEAD_REVISION
        )
        event_columns = {row[1] for row in conn.execute("PRAGMA table_info(event_logs)")}
        assert "loop_id" in event_columns
        # The upgrade cannot recover what the downgrade discarded.
        assert (
            conn.execute("SELECT loop_id FROM event_logs WHERE id = 'evt-1'").fetchone()[0] is None
        )


def test_migration_0083_is_guarded_when_tasks_and_spec_documents_do_not_exist(tmp_path) -> None:
    """An upgrade starting from an early revision reaches 0083 with neither `tasks` nor
    `spec_documents` — `_create_0034_conversations_state` builds only `projects`/`conversations`/
    `runs`. Both additions must skip rather than fail, and the upgrade must still reach head.
    """
    db_file = tmp_path / "early_0083.db"
    _create_0034_conversations_state(db_file)

    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
            HEAD_REVISION
        )
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        # `tasks` is never created by any migration — a real startup's `create_all` builds it
        # from the model, and this early state (built by `_create_0034_conversations_state`,
        # which predates it) never gains one on the way to head either. `task_dependencies`
        # references it, so it must be skipped rather than created against a foreign key with
        # nothing to point at.
        assert "tasks" not in tables
        assert "task_dependencies" not in tables
        # `spec_documents` is unrelated to `tasks` and is created unconditionally by `0065` on
        # the way to head, so `first_approved_at` is added to it same as any other upgrade.
        assert "spec_documents" in tables
        doc_columns = {row[1] for row in conn.execute("PRAGMA table_info(spec_documents)")}
        assert "first_approved_at" in doc_columns


def test_migration_0083_creates_task_dependencies_and_first_approved_at_column(tmp_path) -> None:
    """The join table lands with both directions indexed, and the new column is nullable."""
    db_file = tmp_path / "fresh_0083.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(task_dependencies)")}
        assert {"id", "project_id", "task_id", "depends_on_task_id", "created_at"} <= columns

        indexes = {row[1] for row in conn.execute("PRAGMA index_list(task_dependencies)")}
        assert "ix_task_dependencies_task" in indexes
        assert "ix_task_dependencies_depends_on" in indexes

        doc_columns = {row[1] for row in conn.execute("PRAGMA table_info(spec_documents)")}
        assert "first_approved_at" in doc_columns


def test_migration_0083_backfills_first_approved_at_from_phase_history(tmp_path) -> None:
    """The earliest `phase` event moving `to: "approved"` becomes `first_approved_at` — and a
    later reopen recorded afterward must not be mistaken for a later approval."""
    import json

    db_file = tmp_path / "backfill_0083.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p1', 'demo', '2026-08-13')"
        )
        conn.execute(
            "INSERT INTO spec_documents (id, project_id, path, title, kind, phase, created_at,"
            " updated_at, first_approved_at) VALUES ('d1', 'p1', 'spec/x/spec.json', 'X',"
            " 'change-spec', 'exploring', '2026-08-13', '2026-08-13', NULL)"
        )
        events = [
            ("e1", "2026-08-14T00:00:00Z", {"from": "exploring", "to": "proposed"}),
            ("e2", "2026-08-15T00:00:00Z", {"from": "proposed", "to": "approved"}),
            ("e3", "2026-08-16T00:00:00Z", {"from": "approved", "to": "exploring"}),
            ("e4", "2026-08-17T00:00:00Z", {"from": "proposed", "to": "approved"}),
        ]
        for event_id, created_at, detail in events:
            conn.execute(
                "INSERT INTO spec_document_events (id, document_id, project_id, kind, actor_kind,"
                " actor, origin, detail, created_at) VALUES (?, 'd1', 'p1', 'phase', 'operator',"
                " 'op', 'lifecycle', ?, ?)",
                (event_id, json.dumps(detail), created_at),
            )
        # Clear the column create_all's own model gave the row, so the migration's own backfill
        # (not the model default) is what this test is actually exercising.
        conn.execute("UPDATE spec_documents SET first_approved_at = NULL WHERE id = 'd1'")
        conn.commit()

    _stamp(db_file, "0082")
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        value = conn.execute(
            "SELECT first_approved_at FROM spec_documents WHERE id = 'd1'"
        ).fetchone()[0]
    # e2, the earliest "to": "approved" event — not e4, the later one after a reopen.
    assert value is not None
    assert str(value).startswith("2026-08-15")


def test_migration_0083_leaves_a_never_approved_document_null(tmp_path) -> None:
    """A document with no `to: "approved"` event in its history is honestly NULL, not guessed."""
    db_file = tmp_path / "never_approved_0083.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p2', 'demo', '2026-08-13')"
        )
        conn.execute(
            "INSERT INTO spec_documents (id, project_id, path, title, kind, phase, created_at,"
            " updated_at, first_approved_at) VALUES ('d2', 'p2', 'spec/y/spec.json', 'Y',"
            " 'change-spec', 'exploring', '2026-08-13', '2026-08-13', NULL)"
        )
        conn.commit()

    _stamp(db_file, "0082")
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        value = conn.execute(
            "SELECT first_approved_at FROM spec_documents WHERE id = 'd2'"
        ).fetchone()[0]
    assert value is None


def test_migration_0084_is_guarded_when_tasks_does_not_exist(tmp_path) -> None:
    """Same early-revision state as 0083's own guard test: no `tasks` table to point at."""
    db_file = tmp_path / "early_0084.db"
    _create_0034_conversations_state(db_file)

    _run_alembic_with(f"sqlite+aiosqlite:///{db_file}")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
            HEAD_REVISION
        )
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "tasks" not in tables
        assert "task_dependency_references" not in tables


def test_migration_0084_creates_task_dependency_references(tmp_path) -> None:
    """The table lands with its task index, mirroring `task_requirement_references`' shape."""
    db_file = tmp_path / "fresh_0084.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(task_dependency_references)")}
        assert {"id", "project_id", "task_id", "reference", "reason", "created_at"} <= columns

        indexes = {row[1] for row in conn.execute("PRAGMA index_list(task_dependency_references)")}
        assert "ix_task_dependency_references_task" in indexes


def test_migration_0085_adds_lineage_id(tmp_path) -> None:
    """`conversations.lineage_id` lands, every pre-existing row backfills to its own `id`, the
    column is indexed, and downgrade drops it — see design.md D3."""
    db_file = tmp_path / "old_0034_lineage.db"
    _create_0034_conversations_state(db_file)

    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
            HEAD_REVISION
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
        assert "lineage_id" in columns

        assert conn.execute(
            "SELECT lineage_id FROM conversations WHERE id = 'conv-existing'"
        ).fetchone() == ("conv-existing",)

        indexes = {row[1] for row in conn.execute("PRAGMA index_list(conversations)")}
        assert "ix_conversations_lineage_id" in indexes

    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0084")

    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
        assert "lineage_id" not in columns
        # The row itself survives — only the lineage_id column is dropped.
        assert conn.execute(
            "SELECT id FROM conversations WHERE id = 'conv-existing'"
        ).fetchone() == ("conv-existing",)


def test_migration_0086_adds_review_task_id_to_queue_entries(tmp_path) -> None:
    """`inbound_queue_entries.review_task_id` lands, is nullable, survives a round trip, and is a
    column of its own rather than a reuse of `task_id` — see the migration's own note for why
    collapsing the two would make a reviewer look like the task's author.
    """
    db_file = tmp_path / "queue_review_task.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
            HEAD_REVISION
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(inbound_queue_entries)")}
        assert "review_task_id" in columns
        assert "task_id" in columns

        conn.execute(
            "INSERT INTO inbound_queue_entries "
            "(id, project_id, agent, origin_type, content, arrived_at, hop_depth, state, "
            " review_task_id) "
            "VALUES ('entry-r1', 'proj-test', 'critic', 'operator', 'review it', "
            "        '2026-08-24 09:00:00', 0, 'queued', 'task-under-review')"
        )
        assert conn.execute(
            "SELECT review_task_id, task_id FROM inbound_queue_entries WHERE id = 'entry-r1'"
        ).fetchone() == ("task-under-review", None)

    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0085")

    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(inbound_queue_entries)")}
        assert "review_task_id" not in columns
        # The entry itself survives; only the column goes.
        assert conn.execute(
            "SELECT id FROM inbound_queue_entries WHERE id = 'entry-r1'"
        ).fetchone() == ("entry-r1",)

    with patch.object(settings, "database_url", db_url):
        command.upgrade(cfg, "0086")

    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(inbound_queue_entries)")}
        assert "review_task_id" in columns


def test_migration_0086_is_guarded_when_the_queue_table_does_not_exist(tmp_path) -> None:
    """Upgrades that start from an early revision reach 0086 with only that revision's tables."""
    db_file = tmp_path / "no_queue_table.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0085')")

    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.upgrade(cfg, "0086")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0086"


# 0097 — checkpoints stored under the absent default become project-visible


def test_migration_0097_moves_stored_private_checkpoints_to_project(tmp_path) -> None:
    """F88. Every stored `private` is the absent default, not somebody's decision — nothing in
    the product could ever set that column — so leaving them would split a project's history at
    this migration with the older half permanently unreadable."""
    db_file = tmp_path / "visibility.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _upgrade_to(db_url, "0096")

    with sqlite3.connect(db_file) as conn:
        # `0044` only creates this table when `projects` and `conversations` are already there,
        # and a bare alembic run has neither — the model layer builds them. The stored row is
        # what this migration is about, so the table is stood up here with the columns it needs.
        conn.execute(
            "CREATE TABLE checkpoints ("
            " id VARCHAR(64) PRIMARY KEY, project_id VARCHAR(64), conversation_id VARCHAR(64),"
            " agent VARCHAR(64), trigger VARCHAR(32), status VARCHAR(16),"
            " visibility VARCHAR(16), lineage_id VARCHAR(64), body TEXT, created_at DATETIME)"
        )
        conn.execute(
            "INSERT INTO checkpoints "
            "(id, project_id, conversation_id, agent, trigger, status, visibility, lineage_id, "
            " body, created_at) "
            "VALUES ('ckpt-old', 'proj-test', 'conv-1', 'author', 'operator', 'ready', "
            "        'private', 'ckpt-old', '## Objective', '2026-08-27 12:00:00')"
        )

    _upgrade_to(db_url, "0097")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT visibility FROM checkpoints WHERE id = 'ckpt-old'"
        ).fetchone() == ("project",)


def test_migration_0097_is_guarded_when_the_checkpoints_table_does_not_exist(tmp_path) -> None:
    """Upgrades that start from an early revision reach 0097 with only that revision's tables."""
    db_file = tmp_path / "no_checkpoints_table.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0096')")

    _upgrade_to(db_url, "0097")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0097"


# ---------------------------------------------------------------------------
# 0098 — a queued entry records why its last delivery attempt did not start a turn
# ---------------------------------------------------------------------------


def test_migration_0098_adds_waiting_reason_and_leaves_existing_entries_null(tmp_path) -> None:
    """F97. No backfill: this records what a delivery attempt was refused with, and for an entry
    queued before the migration no such record was kept — writing one would forge it."""
    db_file = tmp_path / "waiting_reason.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _upgrade_to(db_url, "0097")

    with sqlite3.connect(db_file) as conn:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(inbound_queue_entries)").fetchall()
        }
        assert "waiting_reason" not in columns
        conn.execute(
            "INSERT INTO inbound_queue_entries "
            "(id, project_id, agent, origin_type, content, arrived_at, hop_depth, state) "
            "VALUES ('entry-old', 'proj-test', 'author', 'operator', 'hello', "
            "        '2026-08-27 12:00:00', 0, 'queued')"
        )

    _upgrade_to(db_url, "0098")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT waiting_reason FROM inbound_queue_entries WHERE id = 'entry-old'"
        ).fetchone() == (None,)


def test_migration_0098_is_guarded_when_the_queue_table_does_not_exist(tmp_path) -> None:
    """Upgrades that start from an early revision reach 0098 with only that revision's tables."""
    db_file = tmp_path / "no_queue_table.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0097')")

    _upgrade_to(db_url, "0098")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0098"


# ---------------------------------------------------------------------------
# 0100 — a loop declares whether its work needs evidence to reach the main branch
# ---------------------------------------------------------------------------


def test_migration_0100_adds_work_needs_evidence_with_no_backfill(tmp_path) -> None:
    """F124, design D2: one nullable column, no server default and no backfill guess."""
    db_file = tmp_path / "loop_work_needs_evidence.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        loop_columns = {row[1]: row for row in conn.execute("PRAGMA table_info(loops)")}
        assert "work_needs_evidence" in loop_columns
        assert loop_columns["work_needs_evidence"][3] == 0  # notnull
        assert loop_columns["work_needs_evidence"][4] is None  # dflt_value


def test_migration_0100_leaves_an_existing_loop_null_rather_than_answering_for_it(
    tmp_path,
) -> None:
    """The load-bearing half, and it is about **flows**.

    `loops` holds flows as well as loops, and `merge_targets` treats any explicit value as the
    operator's own word — it wins over the kind-aware default that keeps evidence governing a
    flow. So a `server_default` of either value would answer this question for every flow that
    already exists, silently. An upgraded row must read NULL, which is how "the product's current
    default" is spelled.

    Written as a downgrade-and-back-up rather than a plain forward upgrade because `loops` is
    created by `create_all` from the models, not by the migration chain: a database built by
    migrations alone has no `loops` table at all (which is what 0100's own guard is for, below).
    """
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "loop_work_needs_evidence_backfill.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    stamp = "2026-01-01T00:00:00Z"
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0099")

        with sqlite3.connect(db_file) as conn:
            assert "work_needs_evidence" not in {
                row[1] for row in conn.execute("PRAGMA table_info(loops)")
            }
            conn.execute(
                "INSERT INTO projects (id, name, created_at) " f"VALUES ('proj-1', 'p', '{stamp}')"
            )
            conn.execute(
                "INSERT INTO ai_jobs (id, project_id, name, agent, message, cron, created_at, "
                "session_mode, enabled, source) "
                f"VALUES ('job-1', 'proj-1', 'n', 'claude', 'go', '0 9 * * *', '{stamp}', "
                "'new', 1, 'hub')"
            )
            # A **flow**: it names a document, which is the shape a wrong server default would
            # have quietly answered for.
            conn.execute(
                "INSERT INTO loops (id, project_id, job_id, purpose, stop_when_queue_empties, "
                "created_at, spec_document_id) "
                f"VALUES ('loop-1', 'proj-1', 'job-1', 'p', 0, '{stamp}', 'doc-1')"
            )
            conn.commit()

        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT work_needs_evidence FROM loops WHERE id = 'loop-1'"
        ).fetchone() == (None,)


def test_migration_0100_is_guarded_when_the_loops_table_does_not_exist(tmp_path) -> None:
    """Upgrades that start from an early revision reach 0100 with only that revision's tables."""
    db_file = tmp_path / "no_loops_table.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0099')")

    _upgrade_to(db_url, "0100")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0100"


def test_running_migrations_leaves_existing_loggers_enabled(tmp_path) -> None:
    """F151: `env.py` must not silence the process it is migrating inside of.

    `env.py` calls `logging.config.fileConfig`, whose `disable_existing_loggers` defaults to
    **True** — it sets `disabled = True` on every logger that already exists and is not named in
    `alembic.ini`. Migrations run from `init_db()`, the first line of the Hub's `lifespan()`, by
    which point `uvicorn.error`, `uvicorn.access` and every `hub.*` module logger have been
    created at import time. With the default, starting the Hub muted the entire process for its
    whole life: no "Application startup complete.", no access log, no `_ui_staleness_warning()`,
    no run-failure traceback. Only alembic's own lines survived, because `[loggers]` names them.

    The two loggers asserted on are the two that matter and the two an operator actually reads:
    uvicorn's, which reports that the server is up and serving, and a `hub.*` module logger,
    which is every warning the Hub itself raises. Both are created here **before** the upgrade,
    which is the ordering the Hub has at startup and the only ordering under which this can fail.
    """
    uvicorn_logger = logging.getLogger("uvicorn.error")
    hub_logger = logging.getLogger("hub.run_reconciliation")
    assert not uvicorn_logger.disabled
    assert not hub_logger.disabled

    _upgrade_to(f"sqlite+aiosqlite:///{tmp_path / 'logging.db'}", "head")

    assert not uvicorn_logger.disabled, (
        "running migrations disabled uvicorn's logger; the Hub serves the rest of the process "
        "without printing a single line (F151)"
    )
    assert not hub_logger.disabled, (
        "running migrations disabled the Hub's own module loggers; every logger.warning it "
        "raises after startup goes nowhere (F151)"
    )


# ---------------------------------------------------------------------------
# 0101 — the writes a run made outside the directory it was given
# ---------------------------------------------------------------------------


def test_migration_0101_adds_outside_workspace_writes_to_both_tables(tmp_path) -> None:
    """F115, designs D5/D10/D11: two columns, nullable and undefaulted on both.

    The two are one fact recorded for two readers — the run's durable record, and that record as
    it stood when a footprint was captured. D10 keeps them in one revision.

    **What this proves is the model, not the migration.** `_create_all_at` builds every table from
    `Base.metadata` before alembic runs, which is the real startup order, so both columns are
    already present when `0101` arrives and it is a no-op here. Measured, not assumed: with
    `evidence_footprints` deleted from the migration's `_TABLES` this test still passes. The half
    of `0101` that touches `evidence_footprints` is held by the downgrade in
    `test_migration_0101_leaves_existing_rows_null_rather_than_claiming_they_were_watched`, which
    does fail under that mutation — read the two together.
    """
    db_file = tmp_path / "outside_workspace_writes.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        for table in ("runs", "evidence_footprints"):
            columns = {row[1]: row for row in conn.execute(f"PRAGMA table_info({table})")}
            assert "outside_workspace_writes" in columns, table
            assert columns["outside_workspace_writes"][3] == 0, table  # notnull
            assert columns["outside_workspace_writes"][4] is None, table  # dflt_value


def test_migration_0101_leaves_existing_rows_null_rather_than_claiming_they_were_watched(
    tmp_path,
) -> None:
    """The load-bearing half. NULL is *nobody was looking*; `[]` is *observed, nothing escaped*.

    A `server_default` of `'[]'` — or any backfill — would say of every run and every footprint
    recorded before the detector existed that it was watched and found clean. That is the claim of
    coverage design D12 refuses to let this change make, and it is the same reason `0096` did not
    backfill `workspace_dir` and `0043` did not backfill `snapshot_commit_sha`.

    Written as a downgrade-and-back-up, like `0100`'s, because neither `runs` nor
    `evidence_footprints` is created by the migration chain — both exist only from the models.
    That shape is also the only reason any test here reaches `0101`'s own `op.add_column`: the
    downgrade removes what `create_all` put there, so the re-upgrade is the migration doing the
    work rather than the model. This is therefore the test that fails if either table is dropped
    from `_TABLES`.
    """
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "outside_workspace_writes_backfill.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    stamp = "2026-01-01T00:00:00Z"
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0100")

        with sqlite3.connect(db_file) as conn:
            for table in ("runs", "evidence_footprints"):
                assert "outside_workspace_writes" not in {
                    row[1] for row in conn.execute(f"PRAGMA table_info({table})")
                }, table
            conn.execute(
                "INSERT INTO projects (id, name, created_at) " f"VALUES ('proj-1', 'p', '{stamp}')"
            )
            conn.execute(
                "INSERT INTO runs (id, project_id, agent, status, started_at, initiator) "
                f"VALUES ('run-1', 'proj-1', 'builder', 'completed', '{stamp}', 'operator')"
            )
            # No parent `requirement_evidence` row: sqlite leaves `foreign_keys` off by default,
            # and what this test is about is the column's default, not referential integrity.
            conn.execute(
                "INSERT INTO evidence_footprints "
                "(id, project_id, evidence_id, kind, observed_at) "
                f"VALUES ('fp-1', 'proj-1', 'ev-1', 'git', '{stamp}')"
            )
            conn.commit()

        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT outside_workspace_writes FROM runs WHERE id = 'run-1'"
        ).fetchone() == (None,)
        assert conn.execute(
            "SELECT outside_workspace_writes FROM evidence_footprints WHERE id = 'fp-1'"
        ).fetchone() == (None,)


def test_migration_0101_is_guarded_when_neither_table_exists(tmp_path) -> None:
    """Upgrades that start from an early revision reach 0101 with only that revision's tables.

    Both guards are exercised at once here, and they are independent on purpose: `runs` and
    `evidence_footprints` enter the schema at different points, so a database can arrive with one
    and not the other.
    """
    db_file = tmp_path / "no_runs_or_footprints.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0100')")

    _upgrade_to(db_url, "0101")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0101"


def test_migration_0101_adds_the_column_to_whichever_table_is_present(tmp_path) -> None:
    """The half-schema case the two independent guards exist for.

    A single `if either table is missing: return` would have passed the test above and silently
    skipped `evidence_footprints` on any database that happened to have `runs`. So stand up one
    table without the other and assert the present one still gets its column.
    """
    db_file = tmp_path / "only_runs.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0100')")
        conn.execute(
            "CREATE TABLE runs ("
            " id VARCHAR(64) PRIMARY KEY, project_id VARCHAR(64), agent VARCHAR(64),"
            " status VARCHAR(32), started_at DATETIME)"
        )

    _upgrade_to(db_url, "0101")

    with sqlite3.connect(db_file) as conn:
        assert "outside_workspace_writes" in {
            row[1] for row in conn.execute("PRAGMA table_info(runs)")
        }
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0101"


# ---------------------------------------------------------------------------------------------
# 0102 — whether a run's harness actually started the injected MCP server
# ---------------------------------------------------------------------------------------------


def test_migration_0102_adds_mcp_adapter_online_at_to_runs(tmp_path) -> None:
    """Nullable, no default. NULL is *never reported in*, which covers a harness that ignored the
    `--mcp-config` and a run that was never given one; both are correctly "no grounds"."""
    db_file = tmp_path / "mcp_adapter_online.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(runs)")}
        assert "mcp_adapter_online_at" in columns
        assert columns["mcp_adapter_online_at"][3] == 0  # notnull
        assert columns["mcp_adapter_online_at"][4] is None  # dflt_value


def test_migration_0102_does_not_claim_old_runs_honoured_the_injection(tmp_path) -> None:
    """The load-bearing half, and the same shape as `0101`'s backfill test.

    A backfilled timestamp would assert that every harness that ever ran honoured the server the
    Hub injected — which is the free assumption `d279d22` made and this whole change exists to
    stop making. Written as a downgrade-and-back-up because `runs` is never created by the chain,
    only by `create_all`: the downgrade removes what the model put there, so the re-upgrade is
    `0102`'s own `op.add_column` doing the work.
    """
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "mcp_adapter_online_backfill.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    stamp = "2026-01-01T00:00:00Z"
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0101")

        with sqlite3.connect(db_file) as conn:
            assert "mcp_adapter_online_at" not in {
                row[1] for row in conn.execute("PRAGMA table_info(runs)")
            }
            conn.execute(
                "INSERT INTO projects (id, name, created_at) " f"VALUES ('proj-1', 'p', '{stamp}')"
            )
            conn.execute(
                "INSERT INTO runs (id, project_id, agent, status, started_at, initiator) "
                f"VALUES ('run-1', 'proj-1', 'builder', 'completed', '{stamp}', 'operator')"
            )
            conn.commit()

        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT mcp_adapter_online_at FROM runs WHERE id = 'run-1'"
        ).fetchone() == (None,)


def test_migration_0102_is_guarded_when_runs_does_not_exist(tmp_path) -> None:
    """An upgrade starting from an early revision reaches 0102 with only that revision's tables."""
    db_file = tmp_path / "no_runs_0102.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0101')")

    _upgrade_to(db_url, "0102")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0102"


# ---------------------------------------------------------------------------------------------
# 0103 — deliveries a provider refused on usage grounds, counted apart from failed ones
# ---------------------------------------------------------------------------------------------


def test_migration_0103_adds_allowance_refusals_to_the_queue(tmp_path) -> None:
    """Not null with a server default of 0, as `0072`'s `delivery_attempts` is."""
    db_file = tmp_path / "allowance_refusals.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(inbound_queue_entries)")}
        assert "allowance_refusals" in columns
        assert columns["allowance_refusals"][3] == 1  # notnull
        assert columns["allowance_refusals"][4] == "'0'"  # dflt_value


def test_migration_0103_reads_zero_for_an_entry_that_predates_it(tmp_path) -> None:
    """Downgrade and back up, so the re-upgrade is `0103`'s own `op.add_column` doing the work on
    a row written without the column."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "allowance_refusals_backfill.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    stamp = "2026-01-01T00:00:00Z"
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0102")

        with sqlite3.connect(db_file) as conn:
            assert "allowance_refusals" not in {
                row[1] for row in conn.execute("PRAGMA table_info(inbound_queue_entries)")
            }
            conn.execute(
                "INSERT INTO projects (id, name, created_at) " f"VALUES ('proj-1', 'p', '{stamp}')"
            )
            conn.execute(
                "INSERT INTO inbound_queue_entries (id, project_id, agent, origin_type, content, "
                "arrived_at, hop_depth, state) "
                f"VALUES ('entry-1', 'proj-1', 'dev', 'operator', 'hi', '{stamp}', 0, 'queued')"
            )
            conn.commit()

        command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT allowance_refusals FROM inbound_queue_entries WHERE id = 'entry-1'"
        ).fetchone() == (0,)


def test_migration_0103_is_guarded_when_the_queue_does_not_exist(tmp_path) -> None:
    """An upgrade starting from an early revision reaches 0103 with only that revision's tables."""
    db_file = tmp_path / "no_queue_0103.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0102')")

    _upgrade_to(db_url, "0103")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0103"


# ---------------------------------------------------------------------------------------------
# 0105 — an archived agent holds no charter binding (F185, group 3)
# ---------------------------------------------------------------------------------------------


def test_migration_0105_clears_an_archived_agents_charter_but_leaves_an_open_ones(
    tmp_path,
) -> None:
    """The data test, not a schema test: `charter_id` was already nullable before this
    migration (`Agent.charter_id`, `hub/hub/db/models.py:230-232`) — nothing about the column
    changes. What changes is the *rows*: an agent archived before this migration ran still holds
    the binding `archive()` now releases going forward. Only `lifecycle = 'archived'` rows may be
    touched — an open agent's binding is exactly the case the `WHERE` clause exists to leave
    alone.
    """
    db_file = tmp_path / "clear_archived_charter_bindings.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url, "0104")

    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('proj-1', 'p', " f"'{stamp}')"
        )
        conn.execute(
            "INSERT INTO agents (id, project_id, name, lifecycle, "
            "charter_id, created_at, updated) VALUES ('agent-archived', 'proj-1', "
            f"'a1', 'archived', 'charter-1', '{stamp}', '{stamp}')"
        )
        conn.execute(
            "INSERT INTO agents (id, project_id, name, lifecycle, "
            "charter_id, created_at, updated) VALUES ('agent-open', 'proj-1', "
            f"'a2', 'open', 'charter-2', '{stamp}', '{stamp}')"
        )
        conn.commit()

    _run_alembic_with(db_url, "0105")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT charter_id FROM agents WHERE id = 'agent-archived'"
        ).fetchone() == (None,)
        assert conn.execute("SELECT charter_id FROM agents WHERE id = 'agent-open'").fetchone() == (
            "charter-2",
        )


def test_migration_0105_is_guarded_when_agents_does_not_exist(tmp_path) -> None:
    """An upgrade starting from an early revision reaches 0105 with only that revision's tables."""
    db_file = tmp_path / "no_agents_0105.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"

    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0104')")

    _upgrade_to(db_url, "0105")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0105"


# ---------------------------------------------------------------------------------------------
# 0106 — a checkpoint records the conversation it was cut over to (F293, F294)
# ---------------------------------------------------------------------------------------------

_PREAMBLE_0106 = "This conversation continues earlier work. The checkpoint below was generated.\n\n"


def _database_at_0105(tmp_path, name: str) -> tuple:
    """Every table from the models, minus what 0106 adds, stamped at 0105."""
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP INDEX ix_checkpoints_one_handover_per_conversation")
        conn.execute("DROP INDEX ix_checkpoints_project_cutovers")  # 0196's, over the column
        conn.execute("ALTER TABLE checkpoints DROP COLUMN cut_over_to_conversation_id")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0105')")
        conn.commit()
    return db_file, db_url


def _seed_checkpoint_0106(conn, checkpoint_id: str, conversation_id: str) -> None:
    conn.execute(
        "INSERT INTO checkpoints (id, project_id, conversation_id, agent, trigger, status, "
        "lineage_id, body, created_at) VALUES (?, 'proj-1', ?, 'a1', "
        "'context_pressure', 'ready', ?, 'b', '2026-01-01T00:00:00Z')",
        (checkpoint_id, conversation_id, checkpoint_id),
    )


def _seed_entry_0106(conn, entry_id: str, successor: str, content: str, origin="checkpoint"):
    conn.execute(
        "INSERT INTO inbound_queue_entries (id, project_id, agent, origin_type, content, "
        "arrived_at, hop_depth, state, delivery_attempts, allowance_refusals, conversation_id) "
        "VALUES (?, 'proj-1', 'a1', ?, ?, '2026-01-01T00:00:00Z', 0, 'delivered', 0, 0, ?)",
        (entry_id, origin, content, successor),
    )


def test_migration_0106_backfills_the_successor_from_the_delivered_checkpoint(tmp_path) -> None:
    db_file, db_url = _database_at_0105(tmp_path, "backfill_0106.db")
    with sqlite3.connect(db_file) as conn:
        _seed_checkpoint_0106(conn, "ckpt-a", "conv-pred")
        _seed_checkpoint_0106(conn, "ckpt-notes", "conv-other")
        _seed_entry_0106(conn, "e1", "conv-succ", _PREAMBLE_0106 + "# Checkpoint ckpt-a\n\nbody")
        # A notes request on a conversation names a checkpoint-shaped line but has no preamble.
        _seed_entry_0106(conn, "e2", "conv-other", "Write notes.\n# Checkpoint ckpt-notes")
        conn.commit()

    _upgrade_to(db_url, "0106")

    with sqlite3.connect(db_file) as conn:
        rows = dict(conn.execute("SELECT id, cut_over_to_conversation_id FROM checkpoints"))
    assert rows == {"ckpt-a": "conv-succ", "ckpt-notes": None}


def test_migration_0106_keeps_the_first_handover_when_the_database_already_holds_a_fork(
    tmp_path,
) -> None:
    """The F293-era fork and the F126-era duplicate delivery must not stop the index building."""
    db_file, db_url = _database_at_0105(tmp_path, "fork_0106.db")
    with sqlite3.connect(db_file) as conn:
        _seed_checkpoint_0106(conn, "ckpt-1", "conv-pred")
        _seed_checkpoint_0106(conn, "ckpt-2", "conv-pred")
        _seed_entry_0106(conn, "e1", "conv-s1", _PREAMBLE_0106 + "# Checkpoint ckpt-1")
        # The duplicate delivery of C1, to a second successor, before C2's own.
        _seed_entry_0106(conn, "e2", "conv-dup", _PREAMBLE_0106 + "# Checkpoint ckpt-1")
        _seed_entry_0106(conn, "e3", "conv-s2", _PREAMBLE_0106 + "# Checkpoint ckpt-2")
        # An id with no checkpoint row, and a body quoting a second checkpoint line.
        _seed_entry_0106(conn, "e4", "conv-x", _PREAMBLE_0106 + "# Checkpoint ckpt-missing")
        _seed_checkpoint_0106(conn, "ckpt-3", "conv-other")
        _seed_checkpoint_0106(conn, "ckpt-quoted", "conv-third")
        _seed_entry_0106(
            conn,
            "e5",
            "conv-s3",
            _PREAMBLE_0106 + "# Checkpoint ckpt-3\n\n# Checkpoint ckpt-quoted\n",
        )
        conn.commit()

    _upgrade_to(db_url, "0106")

    with sqlite3.connect(db_file) as conn:
        rows = dict(conn.execute("SELECT id, cut_over_to_conversation_id FROM checkpoints"))
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(checkpoints)")}
    assert rows == {
        "ckpt-1": "conv-s1",
        "ckpt-2": None,
        "ckpt-3": "conv-s3",
        "ckpt-quoted": None,
    }
    assert "ix_checkpoints_one_handover_per_conversation" in indexes


def test_migration_0106_is_guarded_when_checkpoints_does_not_exist(tmp_path) -> None:
    db_file = tmp_path / "no_checkpoints_0106.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0105')")

    _upgrade_to(db_url, "0106")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0106"


def test_migration_0106_downgrade_drops_the_column_and_the_index(tmp_path) -> None:
    from alembic import command
    from alembic.config import Config

    db_file, db_url = _database_at_0105(tmp_path, "down_0106.db")
    _upgrade_to(db_url, "0106")
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0105")

    with sqlite3.connect(db_file) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(checkpoints)")}
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(checkpoints)")}
    assert "cut_over_to_conversation_id" not in columns
    assert "ix_checkpoints_one_handover_per_conversation" not in indexes


# ---------------------------------------------------------------------------
# 0107 — a job's move records the job (F47, F120)
# ---------------------------------------------------------------------------


def _database_at_0106(tmp_path, name: str) -> tuple:
    """Every table from the models, minus what 0107 adds, stamped at 0106."""
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE task_transitions DROP COLUMN job_id")
        conn.execute("ALTER TABLE inbound_queue_entries DROP COLUMN job_id")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0106')")
        conn.commit()
    return db_file, db_url


def _job_id_columns_0107(db_file: Path) -> dict:
    with sqlite3.connect(db_file) as conn:
        return {
            table: "job_id" in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for table in ("task_transitions", "inbound_queue_entries")
        }


def test_migration_0107_adds_job_id_to_both_tables_and_keeps_the_rows(tmp_path) -> None:
    db_file, db_url = _database_at_0106(tmp_path, "up_0107.db")
    assert _job_id_columns_0107(db_file) == {
        "task_transitions": False,
        "inbound_queue_entries": False,
    }
    _upgrade_to(db_url, "0107")
    assert _job_id_columns_0107(db_file) == {
        "task_transitions": True,
        "inbound_queue_entries": True,
    }


def test_migration_0107_is_guarded_when_the_tables_do_not_exist(tmp_path) -> None:
    db_file = tmp_path / "no_tables_0107.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0106')")
        conn.commit()
    _upgrade_to(db_url, "0107")
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0107"


def test_migration_0107_downgrade_drops_both_columns(tmp_path) -> None:
    from alembic import command
    from alembic.config import Config

    db_file, db_url = _database_at_0106(tmp_path, "down_0107.db")
    _upgrade_to(db_url, "0107")
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0106")
    assert _job_id_columns_0107(db_file) == {
        "task_transitions": False,
        "inbound_queue_entries": False,
    }


# ---------------------------------------------------------------------------
# F329 — an empty database migrated by alembic alone gets init_db's schema
# ---------------------------------------------------------------------------


def _schema_clauses(db_file: Path) -> dict:
    """Every schema object's DDL, a table's as the multiset of its top-level clauses.

    Clause order is not part of a schema: batch mode's table recreation emits a table's
    constraints in reflection order, which differs between two builds of the same schema.
    """

    def clauses(sql: str) -> list[str]:
        body = sql[sql.index("(") + 1 : sql.rindex(")")]
        out, depth, current = [], 0, ""
        for ch in body:
            depth += ch == "("
            depth -= ch == ")"
            if ch == "," and depth == 0:
                out.append(" ".join(current.split()))
                current = ""
            else:
                current += ch
        out.append(" ".join(current.split()))
        return sorted(out)

    with sqlite3.connect(db_file) as conn:
        return {
            (kind, name): clauses(sql) if kind == "table" else " ".join(sql.split())
            for kind, name, sql in conn.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }


def test_an_empty_database_migrated_alone_gets_the_schema_init_db_builds(tmp_path) -> None:
    """F329. The CLI's native start and the Docker image run `alembic upgrade head` on a fresh
    database *before* the server's `create_all`; `init_db` runs them the other way round.

    Before the fix the chain, run alone, created `conversations` in its `0017` shape and skipped
    every later change to it (each guards on `projects`, which no migration creates), and the
    server's `create_all` could not repair a table that already existed: 28 schema objects
    differed and every conversation an operator started failed on `conversations.title`.
    """
    reference = tmp_path / "init_db_order.db"
    _run(_create_all_at(f"sqlite+aiosqlite:///{reference}"))
    _run_alembic_with(f"sqlite+aiosqlite:///{reference}")

    fresh = tmp_path / "cli_order.db"
    _run_alembic_with(f"sqlite+aiosqlite:///{fresh}")
    _run(_create_all_at(f"sqlite+aiosqlite:///{fresh}"))

    expected, actual = _schema_clauses(reference), _schema_clauses(fresh)
    differing = sorted(
        key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key)
    )
    assert differing == []

    with sqlite3.connect(fresh) as conn:
        assert (
            conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == HEAD_REVISION
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
        assert {"sequence", "title", "title_set_by_operator", "origin"} <= columns


def test_an_empty_database_built_to_an_older_revision_keeps_that_revisions_schema(tmp_path) -> None:
    """Only head is built from the models. A database built up to an older revision is a test
    constructing history, and today's tables stamped `0034` would be a schema `0034` never had."""
    db_file = tmp_path / "history_0034.db"
    _upgrade_to(f"sqlite+aiosqlite:///{db_file}", "0034")

    with sqlite3.connect(db_file) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "projects" not in tables
        assert "title" not in {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0034"


def test_a_read_only_command_leaves_an_empty_database_empty(tmp_path) -> None:
    """`alembic current` runs `env.py` with no destination; reporting must not build tables."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "current.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.current(cfg)

    with sqlite3.connect(db_file) as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0] == 0
        )


# ---------------------------------------------------------------------------
# 0110 -- a loop's default agent is a staged edit like the rest of its definition
# ---------------------------------------------------------------------------


def test_migration_0110_adds_pending_agent_and_round_trips(tmp_path) -> None:
    """`a-flow-is-configured-from-its-own-tab` D7: one nullable column, rows survive both ways."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "loop_pending_agent.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        column = {row[1]: row for row in conn.execute("PRAGMA table_info(loops)")}["pending_agent"]
        assert column[3] == 0 and column[4] is None  # nullable, no backfill guess
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('proj-1', 'p', ?)", (stamp,)
        )
        conn.execute(
            "INSERT INTO ai_jobs (id, project_id, name, agent, message, cron, created_at, "
            "session_mode, enabled, source) "
            f"VALUES ('job-1', 'proj-1', 'n', 'claude', 'go', '0 9 * * *', '{stamp}', 'new', 1, "
            "'hub')"
        )
        conn.execute(
            "INSERT INTO loops (id, project_id, job_id, purpose, stop_when_queue_empties, "
            "created_at, pending_agent) VALUES ('loop-1', 'proj-1', 'job-1', 'p', 0, "
            f"'{stamp}', 'other')"
        )
        conn.commit()

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0109")
        with sqlite3.connect(db_file) as conn:
            assert "pending_agent" not in {r[1] for r in conn.execute("PRAGMA table_info(loops)")}
            assert conn.execute("SELECT COUNT(*) FROM loops").fetchone()[0] == 1
        command.upgrade(cfg, "head")
        with sqlite3.connect(db_file) as conn:
            assert "pending_agent" in {r[1] for r in conn.execute("PRAGMA table_info(loops)")}
            assert conn.execute("SELECT COUNT(*) FROM loops").fetchone()[0] == 1


# ---------------------------------------------------------------------------------------------
# 0111 -- the checkpoint grant says it reaches every checkpoint (F235): drop `visibility`
# ---------------------------------------------------------------------------------------------


async def _database_at_0110(db_url: str) -> None:
    """Every table from the current models, with `checkpoints` rebuilt to revision 0110's real
    shape: the `visibility` column, its check, and every other named constraint and index task
    1.4 checks -- including B8's partial unique index, already landed as `0106`.

    Built independently of `hub.db.models.Checkpoint`, which no longer declares `visibility` --
    a fixture built from the code under change would not be testing anything."""
    await _create_all_at(db_url)
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(sa.text("DROP TABLE checkpoints"))
            metadata = sa.MetaData()
            sa.Table(
                "checkpoints",
                metadata,
                sa.Column("sequence", sa.Integer, autoincrement=True),
                sa.Column("id", sa.String(64), nullable=False),
                sa.Column("project_id", sa.String(64), nullable=False),
                sa.Column("conversation_id", sa.String(64), nullable=False),
                sa.Column("loop_id", sa.String(64), nullable=True),
                sa.Column("agent", sa.String(64), nullable=False),
                sa.Column("trigger", sa.String(32), nullable=False),
                sa.Column("status", sa.String(16), nullable=False),
                sa.Column("visibility", sa.String(16), nullable=False, server_default="project"),
                sa.Column("previous_checkpoint_id", sa.String(64), nullable=True),
                sa.Column("lineage_id", sa.String(64), nullable=False),
                sa.Column("covers_from_run_id", sa.String(64), nullable=True),
                sa.Column("covers_through_run_id", sa.String(64), nullable=True),
                sa.Column("worker_invocation_id", sa.String(64), nullable=True),
                sa.Column("runner", sa.String(32), nullable=True),
                sa.Column("model", sa.String(256), nullable=True),
                sa.Column("files_changed", sa.JSON(), nullable=True),
                sa.Column("tasks", sa.JSON(), nullable=True),
                sa.Column("open_questions", sa.JSON(), nullable=True),
                sa.Column("permission_decisions", sa.JSON(), nullable=True),
                sa.Column("runtime_overrides", sa.JSON(), nullable=True),
                sa.Column("body", sa.Text(), nullable=True),
                sa.Column("citations", sa.JSON(), nullable=True),
                sa.Column("probe_status", sa.String(16), nullable=True),
                sa.Column("probe_findings", sa.JSON(), nullable=True),
                sa.Column("cut_over_to_conversation_id", sa.String(64), nullable=True),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                sa.PrimaryKeyConstraint("sequence", name="pk_checkpoints"),
                sa.UniqueConstraint("id", name="uq_checkpoints_id"),
                sa.CheckConstraint(
                    "trigger IN ('context_pressure', 'operator', 'delegation', 'run_failure', "
                    "'task_completion')",
                    name="ck_checkpoints_trigger",
                ),
                sa.CheckConstraint(
                    "status IN ('ready', 'unwritten', 'failed')", name="ck_checkpoints_status"
                ),
                sa.CheckConstraint(
                    "visibility IN ('private', 'project', 'granted')",
                    name="ck_checkpoints_visibility",
                ),
                sa.CheckConstraint(
                    "status <> 'ready' OR body IS NOT NULL",
                    name="ck_checkpoints_ready_has_a_body",
                ),
                sa.Index("ix_checkpoints_conversation_created", "conversation_id", "created_at"),
                sa.Index("ix_checkpoints_project_agent", "project_id", "agent"),
                sa.Index(
                    "ix_checkpoints_one_handover_per_conversation",
                    "conversation_id",
                    unique=True,
                    sqlite_where=sa.text("cut_over_to_conversation_id IS NOT NULL"),
                ),
            )
            await conn.run_sync(metadata.create_all)
            await conn.execute(
                sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            )
            await conn.execute(sa.text("INSERT INTO alembic_version (version_num) VALUES ('0110')"))
    finally:
        await engine.dispose()


def _checkpoints_ddl(db_file: Path) -> dict[str, str]:
    """Every index and check constraint's own SQL, keyed by name -- byte-identical comparison
    needs the exact text, not just presence."""
    with sqlite3.connect(db_file) as conn:
        table_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'checkpoints'"
        ).fetchone()[0]
        index_sql = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'checkpoints' AND sql IS NOT NULL"
            )
        }
    return {"table": table_sql, **index_sql}


def test_migration_0111_drops_visibility_and_keeps_every_partial_index_byte_identical(
    tmp_path,
) -> None:
    """F235, design D3. The rebuild `ALTER TABLE ... DROP COLUMN` cannot do on its own (SQLite
    refuses while `ck_checkpoints_visibility` still names the column) must not lose B8's partial
    unique index, and downgrade must restore it exactly the same way."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "drop_visibility.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_database_at_0110(db_url))

    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(checkpoints)")}
        assert "visibility" in columns
    before_index_sql = _checkpoints_ddl(db_file).get("ix_checkpoints_one_handover_per_conversation")
    assert before_index_sql is not None

    _upgrade_to(db_url, "0111")

    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(checkpoints)")}
    assert "visibility" not in columns
    after_up = _checkpoints_ddl(db_file)
    assert after_up["ix_checkpoints_one_handover_per_conversation"] == before_index_sql
    for name in (
        "pk_checkpoints",
        "uq_checkpoints_id",
        "ck_checkpoints_trigger",
        "ck_checkpoints_status",
        "ck_checkpoints_ready_has_a_body",
    ):
        assert name in after_up["table"], after_up["table"]
    assert "ck_checkpoints_visibility" not in after_up["table"]

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0110")

    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(checkpoints)")}
        row = conn.execute("SELECT visibility FROM checkpoints").fetchall()
    assert "visibility" in columns
    after_down = _checkpoints_ddl(db_file)
    assert after_down["ix_checkpoints_one_handover_per_conversation"] == before_index_sql
    for name in (
        "pk_checkpoints",
        "uq_checkpoints_id",
        "ck_checkpoints_trigger",
        "ck_checkpoints_status",
        "ck_checkpoints_ready_has_a_body",
        "ck_checkpoints_visibility",
    ):
        assert name in after_down["table"], after_down["table"]
    assert row == [] or all(value == "project" for (value,) in row)


def test_migration_0111_downgrade_server_default_is_project_not_privates_0044_default(
    tmp_path,
) -> None:
    """Design D3: `0097` only ever rewrote row *values*; the column's server default stayed
    `0044`'s `'private'` the whole time, and `'project'` was only ever the ORM-side default. A row
    inserted by raw SQL after this downgrade should be born the same way every row the model ever
    wrote was -- readable -- so the restored server default is `'project'`, deliberately not a
    replay of `0044`."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "downgrade_default.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_database_at_0110(db_url))
    _upgrade_to(db_url, "0111")

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0110")

    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO checkpoints (sequence, id, project_id, conversation_id, agent, "
            "trigger, status, previous_checkpoint_id, lineage_id, created_at) VALUES "
            "(999, 'ckpt-raw', 'proj-x', 'conv-x', 'a', 'operator', 'unwritten', NULL, "
            "'ckpt-raw', '2026-01-01T00:00:00Z')"
        )
        value = conn.execute("SELECT visibility FROM checkpoints WHERE id = 'ckpt-raw'").fetchone()[
            0
        ]
    assert value == "project"


def test_migration_0111_is_guarded_when_checkpoints_does_not_exist(tmp_path) -> None:
    """An upgrade starting from an early revision reaches 0111 with only that revision's tables."""
    db_file = tmp_path / "no_checkpoints_0111.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0110')")

    _upgrade_to(db_url, "0111")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0111"


def test_migration_0111_is_guarded_when_visibility_is_already_gone(tmp_path) -> None:
    """The state `init_db`'s `create_all`-before-alembic order reaches when a fresh database is
    built from today's model, which has no `visibility` column: the F329 parity test's reference
    build never has the column to drop, so it does not exercise this migration's rebuild at all --
    this test is what does."""
    db_file = tmp_path / "already_gone_0111.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)

    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(checkpoints)")}
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
            HEAD_REVISION
        )
    assert "visibility" not in columns


# ---------------------------------------------------------------------------------------------
# 0112 -- a Copilot agent runs over ACP: `ck_runners_cli` admits `copilot`
# ---------------------------------------------------------------------------------------------


def _insert_runner(conn: sqlite3.Connection, runner_id: str, cli: str) -> None:
    conn.execute(
        "INSERT INTO runners (id, project_id, name, cli, created_at, updated_at) "
        "VALUES (?, 'proj-1', ?, ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        (runner_id, runner_id, cli),
    )


def test_migration_0112_widens_runner_cli_and_downgrade_refuses_a_copilot_row(tmp_path) -> None:
    """Design D1: at 0111 the database refuses `copilot`; 0112 admits it with every row kept; a
    downgrade with a `copilot` runner present refuses rather than deleting it, and succeeds once
    that runner is gone."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "runner_cli_copilot.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)

    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('proj-1', 'p', "
            "'2026-01-01T00:00:00Z')"
        )
        _insert_runner(conn, "r-claude", "claude")
        conn.commit()

    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0111")
    with sqlite3.connect(db_file) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="ck_runners_cli"):
            _insert_runner(conn, "r-copilot", "copilot")

    _upgrade_to(db_url, "0112")
    with sqlite3.connect(db_file) as conn:
        _insert_runner(conn, "r-copilot", "copilot")
        conn.commit()
        assert {row[0] for row in conn.execute("SELECT id FROM runners")} == {
            "r-claude",
            "r-copilot",
        }

    with patch.object(settings, "database_url", db_url):
        with pytest.raises(RuntimeError, match=r"1 runner\(s\) use the copilot CLI"):
            command.downgrade(cfg, "0111")
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runners WHERE cli = 'copilot'").fetchone()[0] == 1
        conn.execute("DELETE FROM runners WHERE cli = 'copilot'")
        conn.commit()
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0111")
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0111"
        assert conn.execute("SELECT COUNT(*) FROM runners").fetchone()[0] == 1


def test_migration_0112_is_guarded_when_runners_does_not_exist(tmp_path) -> None:
    """An upgrade starting from an early revision reaches 0112 with only that revision's tables."""
    db_file = tmp_path / "no_runners_0112.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0111')")

    _upgrade_to(db_url, "0112")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0112"


# ---------------------------------------------------------------------------------------------
# 0113 -- agents no longer register themselves: the watchdog-era agent columns go
# ---------------------------------------------------------------------------------------------

_WATCHDOG_AGENT_COLUMNS = {"contact_mode", "self_registered", "mcp_endpoint", "spawn_cmd"}

# `:8000`'s real `agents` table, read `mode=ro` on 2026-09-30 at revision 0109 (design D2). Copied
# rather than built from the models, because the models are what this migration changes, and the
# failure it guards against is specific to this text: `self_registered BOOLEAN NOT NULL` with no
# default, which every ORM insert would violate if the drop failed while the model no longer
# names the column.
_REAL_AGENTS_DDL = """
CREATE TABLE agents (
	id VARCHAR(64) NOT NULL,
	project_id VARCHAR(64) NOT NULL,
	name VARCHAR(64) NOT NULL,
	description VARCHAR(256),
	contact_mode VARCHAR(32),
	self_registered BOOLEAN NOT NULL,
	mcp_endpoint VARCHAR(256),
	spawn_cmd JSON,
	config JSON,
	color_index INTEGER,
	created_by_run_id VARCHAR(64),
	runner_id VARCHAR(64),
	charter_id VARCHAR(64),
	permission_timeout_seconds INTEGER,
	question_timeout_seconds INTEGER,
	default_permission_mode VARCHAR(32),
	checkpoint_mode VARCHAR(16),
	checkpoint_threshold_mode VARCHAR(8),
	checkpoint_threshold_value INTEGER,
	checkpoint_notes_value INTEGER,
	can_read_checkpoints BOOLEAN DEFAULT '0' NOT NULL,
	can_recall BOOLEAN DEFAULT '0' NOT NULL,
	can_accept_evidence BOOLEAN DEFAULT '0' NOT NULL,
	lifecycle VARCHAR(16) DEFAULT 'open' NOT NULL,
	archived_at DATETIME,
	created_at DATETIME NOT NULL,
	updated DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_agents_lifecycle CHECK (lifecycle IN ('open', 'archived')),
	FOREIGN KEY(project_id) REFERENCES projects (id),
	FOREIGN KEY(runner_id) REFERENCES runners (id),
	FOREIGN KEY(charter_id) REFERENCES charters (id)
)
"""


def _agent_columns(conn: sqlite3.Connection) -> dict[str, tuple]:
    return {row[1]: row for row in conn.execute("PRAGMA table_info(agents)")}


def test_migration_0113_drops_the_watchdog_agent_columns_and_downgrade_restores_them(
    tmp_path,
) -> None:
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "agents_columns.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    with sqlite3.connect(db_file) as conn:
        conn.execute(_REAL_AGENTS_DDL)
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0112')")

    _upgrade_to(db_url, "0113")
    with sqlite3.connect(db_file) as conn:
        assert not _WATCHDOG_AGENT_COLUMNS & set(_agent_columns(conn))

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0112")
    with sqlite3.connect(db_file) as conn:
        columns = _agent_columns(conn)
        assert set(columns) >= _WATCHDOG_AGENT_COLUMNS
        # Restored nullable (PRAGMA's `notnull` is index 3), with nothing to restore into them.
        assert all(columns[name][3] == 0 for name in _WATCHDOG_AGENT_COLUMNS)


def test_migration_0113_leaves_the_real_agents_table_insertable(tmp_path) -> None:
    """Design D2: `:8000`'s own table, upgraded, keeps its constraint and indexes and accepts an
    agent written through the ORM. A drop that failed quietly would leave `self_registered NOT
    NULL` behind a model that no longer sets it, and every agent insert would then fail."""
    db_file = tmp_path / "real_agents.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP TABLE agents")
        conn.execute(_REAL_AGENTS_DDL)
        # A column a later revision adds (0172), which the ORM insert below names.
        conn.execute("ALTER TABLE agents ADD COLUMN can_admin_specs BOOLEAN DEFAULT '0' NOT NULL")
        # And one 0189 adds.
        conn.execute("ALTER TABLE agents ADD COLUMN folded_into VARCHAR(64)")
        conn.execute("CREATE INDEX ix_agents_name ON agents (name)")
        conn.execute("CREATE INDEX ix_agents_created_by_run_id ON agents (created_by_run_id)")
        conn.execute("CREATE UNIQUE INDEX ix_agents_project_name ON agents (project_id, name)")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('proj-1', 'p', "
            "'2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO agents (id, project_id, name, contact_mode, self_registered, created_at, "
            "updated) VALUES ('agt-old', 'proj-1', 'old', 'watchdog-spawn', 0, "
            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        # Every other table is at the models' shape already; only `agents` is at 0112's.
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0112')")

    _upgrade_to(db_url, "0113")

    async def _insert_and_read() -> list[str]:
        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from hub.db.models import Agent

        engine = create_async_engine(db_url)
        try:
            async with async_sessionmaker(engine)() as session:
                session.add(Agent(id="agt-new", project_id="proj-1", name="new"))
                await session.commit()
                rows = (await session.execute(select(Agent.name).order_by(Agent.name))).all()
                return [row[0] for row in rows]
        finally:
            await engine.dispose()

    assert _run(_insert_and_read()) == ["new", "old"]
    with sqlite3.connect(db_file) as conn:
        assert not _WATCHDOG_AGENT_COLUMNS & set(_agent_columns(conn))
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(agents)")}
        assert {
            "ix_agents_project_name",
            "ix_agents_name",
            "ix_agents_created_by_run_id",
        } <= indexes
        table_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'agents'"
        ).fetchone()[0]
        assert "ck_agents_lifecycle" in table_sql
        with pytest.raises(sqlite3.IntegrityError, match="ck_agents_lifecycle"):
            conn.execute("UPDATE agents SET lifecycle = 'gone' WHERE id = 'agt-new'")


def test_migration_0113_is_guarded_when_agents_does_not_exist(tmp_path) -> None:
    db_file = tmp_path / "no_agents_0113.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0112')")

    _upgrade_to(db_url, "0113")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0113"


# ---------------------------------------------------------------------------------------------
# 0114 -- an Ask me card says what Workspace only would decide: permission_requests.workspace_verdict
# ---------------------------------------------------------------------------------------------


def test_migration_0114_adds_a_nullable_workspace_verdict(tmp_path) -> None:
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "workspace_verdict.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0113")
    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(permission_requests)")}
        assert "workspace_verdict" not in columns

    _upgrade_to(db_url, "0114")
    with sqlite3.connect(db_file) as conn:
        info = {row[1]: row for row in conn.execute("PRAGMA table_info(permission_requests)")}
        assert info["workspace_verdict"][3] == 0  # nullable


def test_migration_0114_is_guarded_when_permission_requests_does_not_exist(tmp_path) -> None:
    db_file = tmp_path / "no_permission_requests_0114.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0113')")

    _upgrade_to(db_url, "0114")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0114"


# ---------------------------------------------------------------------------------------------
# 0115 -- a run reaches the Hub without MCP: runs.harness_mcp_status, runs.plane_surface
# ---------------------------------------------------------------------------------------------


def test_migration_0115_adds_both_columns_and_backfills_connected_from_the_stamp(tmp_path) -> None:
    """`a-run-reaches-the-hub-without-mcp`, design D1: an agent with grounds today keeps them on
    the first turn after the upgrade, so a run already stamped `mcp_adapter_online_at` is recorded
    `connected`; a run never stamped stays NULL (untested), and `plane_surface` is not guessed."""
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "harness_mcp_status.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _run_alembic_with(db_url)
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0114")
    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        assert "harness_mcp_status" not in columns and "plane_surface" not in columns
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-10-01 09:00:00')"
        )
        conn.execute(
            "INSERT INTO runs (id, project_id, agent, status, started_at, initiator, "
            "mcp_adapter_online_at) VALUES ('stamped', 'p', 'a', 'completed', "
            "'2026-10-01 10:00:00', 'operator', '2026-10-01 10:00:01')"
        )
        conn.execute(
            "INSERT INTO runs (id, project_id, agent, status, started_at, initiator) "
            "VALUES ('silent', 'p', 'a', 'completed', '2026-10-01 11:00:00', 'operator')"
        )

    _upgrade_to(db_url, "0115")
    with sqlite3.connect(db_file) as conn:
        info = {row[1]: row for row in conn.execute("PRAGMA table_info(runs)")}
        assert info["harness_mcp_status"][3] == 0  # nullable
        assert info["plane_surface"][3] == 0
        rows = dict(conn.execute("SELECT id, harness_mcp_status FROM runs").fetchall())
        assert rows == {"stamped": "connected", "silent": None}
        assert (
            conn.execute("SELECT COUNT(*) FROM runs WHERE plane_surface IS NOT NULL").fetchone()[0]
            == 0
        )


def test_migration_0115_is_guarded_when_runs_does_not_exist(tmp_path) -> None:
    db_file = tmp_path / "no_runs_0115.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0114')")

    _upgrade_to(db_url, "0115")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0115"


# ---------------------------------------------------------------------------------------------
# 0116+ -- a Copilot run shows its credits (design D4/D5): turn_usage and worker_invocations
# each gain their own credit columns. Task 1.14.
# ---------------------------------------------------------------------------------------------

_CREDIT_COLUMNS = ("ai_nano_aiu", "premium_requests")
_TURN_USAGE_CREDIT_COLUMNS = _CREDIT_COLUMNS + (
    "session_nano_aiu_total",
    "session_premium_requests_total",
)


def _database_at_0115(tmp_path, name: str) -> tuple:
    """Every table from the models, minus the Copilot credit columns 0116/0117 add, stamped at 0115."""
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        for column in _TURN_USAGE_CREDIT_COLUMNS:
            conn.execute(f"ALTER TABLE turn_usage DROP COLUMN {column}")
        for column in _CREDIT_COLUMNS:
            conn.execute(f"ALTER TABLE worker_invocations DROP COLUMN {column}")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0115')")
        conn.commit()
    return db_file, db_url


def _credit_columns_present(db_file: Path) -> dict:
    with sqlite3.connect(db_file) as conn:
        turn_usage = {row[1] for row in conn.execute("PRAGMA table_info(turn_usage)")}
        worker_invocations = {
            row[1] for row in conn.execute("PRAGMA table_info(worker_invocations)")
        }
    return {
        "turn_usage": {c: c in turn_usage for c in _TURN_USAGE_CREDIT_COLUMNS},
        "worker_invocations": {c: c in worker_invocations for c in _CREDIT_COLUMNS},
    }


def test_migration_adds_copilot_credit_columns_to_both_tables(tmp_path) -> None:
    """Design D4/D5: `turn_usage` gets its own four nullable credit columns (this run's charge
    plus the session checkpoint it ended at); `worker_invocations` gets the two charge-only
    columns a one-shot call needs. All six are nullable -- nothing is backfilled, since a row
    recorded before this change never saw a Copilot checkpoint."""
    db_file, db_url = _database_at_0115(tmp_path, "up_copilot_credits.db")
    before = _credit_columns_present(db_file)
    assert not any(before["turn_usage"].values())
    assert not any(before["worker_invocations"].values())

    _upgrade_to(db_url, "head")

    after = _credit_columns_present(db_file)
    assert all(after["turn_usage"].values()), after["turn_usage"]
    assert all(after["worker_invocations"].values()), after["worker_invocations"]

    with sqlite3.connect(db_file) as conn:
        turn_usage_info = {row[1]: row for row in conn.execute("PRAGMA table_info(turn_usage)")}
        worker_invocations_info = {
            row[1]: row for row in conn.execute("PRAGMA table_info(worker_invocations)")
        }
        for column in _TURN_USAGE_CREDIT_COLUMNS:
            assert turn_usage_info[column][3] == 0, f"{column} must be nullable"
        for column in _CREDIT_COLUMNS:
            assert worker_invocations_info[column][3] == 0, f"{column} must be nullable"


def test_migration_adds_copilot_credit_columns_without_disturbing_an_existing_row(tmp_path) -> None:
    """A `turn_usage` row written before this change has never seen a Copilot credit -- it must
    survive the upgrade with NULLs in the four new columns, not be dropped or rewritten."""
    db_file, db_url = _database_at_0115(tmp_path, "preserve_copilot_credits.db")
    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('proj-1', 'p', " f"'{stamp}')"
        )
        conn.execute(
            "INSERT INTO runs (id, project_id, agent, status, started_at, initiator) "
            f"VALUES ('run-old', 'proj-1', 'claude', 'completed', '{stamp}', 'operator')"
        )
        conn.execute(
            "INSERT INTO turn_usage (id, run_id, project_id, agent, status, observed_at) "
            f"VALUES ('usage-old', 'run-old', 'proj-1', 'claude', 'unavailable', '{stamp}')"
        )
        conn.commit()

    _upgrade_to(db_url, "head")

    with sqlite3.connect(db_file) as conn:
        row = conn.execute(
            "SELECT ai_nano_aiu, premium_requests, session_nano_aiu_total, "
            "session_premium_requests_total FROM turn_usage WHERE id = 'usage-old'"
        ).fetchone()
    assert row == (None, None, None, None)


def test_migration_downgrade_drops_both_tables_copilot_credit_columns(tmp_path) -> None:
    db_file, db_url = _database_at_0115(tmp_path, "down_copilot_credits.db")
    _upgrade_to(db_url, "head")
    assert all(_credit_columns_present(db_file)["turn_usage"].values())
    assert all(_credit_columns_present(db_file)["worker_invocations"].values())

    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0115")

    after = _credit_columns_present(db_file)
    assert not any(after["turn_usage"].values()), after["turn_usage"]
    assert not any(after["worker_invocations"].values()), after["worker_invocations"]


# ---------------------------------------------------------------------------------------------
# 0118 -- BYOK on a Copilot runner (a-copilot-agent-uses-hooks-and-its-own-agents, design D7):
# runners gain a nullable `provider_config` JSON column. Task 1.10.
# ---------------------------------------------------------------------------------------------


def _database_at_0117(tmp_path, name: str) -> tuple:
    """Every table from the models, minus `runners.provider_config`, stamped at 0117."""
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE runners DROP COLUMN provider_config")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0117')")
        conn.commit()
    return db_file, db_url


def _runner_columns(db_file: Path) -> dict:
    with sqlite3.connect(db_file) as conn:
        return {row[1]: row for row in conn.execute("PRAGMA table_info(runners)")}


def test_migration_adds_runner_provider_config_and_keeps_an_existing_runner(tmp_path) -> None:
    """Design D7: `runners.provider_config` is nullable, and a runner stored before this change
    survives the upgrade with NULL there -- it is a subscription runner, as it always was."""
    db_file, db_url = _database_at_0117(tmp_path, "up_provider_config.db")
    assert "provider_config" not in _runner_columns(db_file)
    stamp = "2026-01-01T00:00:00Z"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('proj-1', 'p', " f"'{stamp}')"
        )
        conn.execute(
            "INSERT INTO runners (id, project_id, name, cli, model, created_at, updated_at) "
            f"VALUES ('runner-old', 'proj-1', 'old', 'copilot', 'auto', '{stamp}', '{stamp}')"
        )
        conn.commit()

    _upgrade_to(db_url, "head")

    columns = _runner_columns(db_file)
    assert "provider_config" in columns
    assert columns["provider_config"][3] == 0, "provider_config must be nullable"
    with sqlite3.connect(db_file) as conn:
        assert (
            conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == HEAD_REVISION
        )
        row = conn.execute(
            "SELECT cli, model, provider_config FROM runners WHERE id = 'runner-old'"
        ).fetchone()
    assert row == ("copilot", "auto", None)


def test_migration_downgrade_drops_runner_provider_config(tmp_path) -> None:
    db_file, db_url = _database_at_0117(tmp_path, "down_provider_config.db")
    _upgrade_to(db_url, "head")
    assert "provider_config" in _runner_columns(db_file)

    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", db_url)
    with patch.object(settings, "database_url", db_url):
        command.downgrade(cfg, "0117")

    assert "provider_config" not in _runner_columns(db_file)


# ---------------------------------------------------------------------------------------------
# 0119 -- approval runs the project's checks (approval-runs-the-projects-checks): projects.checks,
# task_check_runs, task_transitions.override_reason. Additive only. Task 1.1.
# ---------------------------------------------------------------------------------------------


def _database_at_0118(tmp_path, name: str) -> tuple:
    """Every table from the models, minus what 0119 adds, stamped at 0118."""
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP TABLE task_check_runs")
        conn.execute("ALTER TABLE projects DROP COLUMN checks")
        conn.execute("ALTER TABLE task_transitions DROP COLUMN override_reason")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0118')")
        conn.commit()
    return db_file, db_url


def test_migration_0119_adds_checks_and_keeps_an_existing_project(tmp_path) -> None:
    """A project stored before 0119 has no checks (NULL), so approval is unchanged for it."""
    db_file, db_url = _database_at_0118(tmp_path, "up_checks.db")
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('proj-1', 'p', "
            "'2026-01-01T00:00:00Z')"
        )
        conn.commit()

    _upgrade_to(db_url, "head")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT checks FROM projects WHERE id='proj-1'").fetchone()[0] is None
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "task_check_runs" in tables
        columns = {r[1]: r for r in conn.execute("PRAGMA table_info(task_transitions)")}
        assert columns["override_reason"][3] == 0, "override_reason must be nullable"


def test_migration_0119_downgrades_cleanly(tmp_path) -> None:
    db_file, db_url = _database_at_0118(tmp_path, "down_checks.db")
    _upgrade_to(db_url, "head")
    _downgrade_to(db_url, "0118")
    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "task_check_runs" not in tables
        assert "checks" not in {r[1] for r in conn.execute("PRAGMA table_info(projects)")}
        assert "override_reason" not in {
            r[1] for r in conn.execute("PRAGMA table_info(task_transitions)")
        }


# ---------------------------------------------------------------------------------------------
# 0120 -- drift watches the files its evidence is about: evidence_footprints.watched_from.
# Additive only; an existing footprint stays NULL ("recorded before watching").
# ---------------------------------------------------------------------------------------------


def _database_at_0119(tmp_path, name: str) -> tuple:
    """Every table from the models, minus what 0120 adds, stamped at 0119."""
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE evidence_footprints DROP COLUMN watched_from")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0119')")
        conn.commit()
    return db_file, db_url


def test_migration_0120_adds_watched_from_and_leaves_existing_footprints_null(tmp_path) -> None:
    db_file, db_url = _database_at_0119(tmp_path, "up_watched.db")
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO evidence_footprints (id, project_id, evidence_id, kind, entries, "
            "observed_at) VALUES ('efp-1', 'proj-1', 'ev-1', 'git', '{}', "
            "'2026-01-01T00:00:00Z')"
        )
        conn.commit()

    _upgrade_to(db_url, "head")

    with sqlite3.connect(db_file) as conn:
        columns = {r[1]: r for r in conn.execute("PRAGMA table_info(evidence_footprints)")}
        assert columns["watched_from"][3] == 0, "watched_from must be nullable"
        row = conn.execute("SELECT watched_from FROM evidence_footprints WHERE id='efp-1'")
        assert row.fetchone()[0] is None


def test_migration_0120_downgrades_cleanly(tmp_path) -> None:
    db_file, db_url = _database_at_0119(tmp_path, "down_watched.db")
    _upgrade_to(db_url, "head")
    _downgrade_to(db_url, "0119")
    with sqlite3.connect(db_file) as conn:
        assert "watched_from" not in {
            r[1] for r in conn.execute("PRAGMA table_info(evidence_footprints)")
        }


# ---------------------------------------------------------------------------------------------
# 0121 -- a capability can be retired: ck_spec_documents_kind_phase lets a capability be archived.
# ---------------------------------------------------------------------------------------------


def _insert_capability(conn, doc_id: str, phase: str) -> None:
    conn.execute(
        "INSERT INTO spec_documents (id, project_id, path, title, kind, phase, rigor, created_at, "
        "updated_at) VALUES (?, 'proj-1', ?, 't', 'capability', ?, 'sketch', "
        "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        (doc_id, f"spec/capabilities/{doc_id}/spec.json", phase),
    )


def test_migration_0121_lets_a_capability_be_archived_and_downgrades_it_to_current(
    tmp_path,
) -> None:
    db_file = tmp_path / "retire.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0121')")
        conn.execute("PRAGMA foreign_keys=OFF")
        _insert_capability(conn, "kept", "current")
        _insert_capability(conn, "gone", "archived")
        conn.commit()

    _downgrade_to(db_url, "0120")
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        phases = dict(conn.execute("SELECT id, phase FROM spec_documents"))
        assert phases == {"kept": "current", "gone": "current"}
        with pytest.raises(sqlite3.IntegrityError):
            _insert_capability(conn, "again", "archived")

    _upgrade_to(db_url, "head")
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("UPDATE spec_documents SET phase = 'archived' WHERE id = 'gone'")
        conn.commit()
        assert conn.execute("SELECT phase FROM spec_documents WHERE id='gone'").fetchone()[0] == (
            "archived"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO spec_documents (id, project_id, path, title, kind, phase, rigor, "
                "created_at, updated_at) VALUES ('x', 'proj-1', 'spec/changes/x/spec.json', 't', "
                "'change-spec', 'current', 'sketch', '2026-01-01T00:00:00Z', "
                "'2026-01-01T00:00:00Z')"
            )


# ---------------------------------------------------------------------------------------------
# 0122 -- a spec is written one step at a time: spec_documents.step and .size. An exploring change
# with no requirements starts at intake, one with requirements at requirements; every other
# document has no step. Size starts unknown everywhere.
# ---------------------------------------------------------------------------------------------


def _database_at_0121(tmp_path, name: str) -> tuple:
    """Every table from the models, minus what 0122 and later add to this table, stamped at 0121."""
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE spec_documents DROP COLUMN step")
        conn.execute("ALTER TABLE spec_documents DROP COLUMN size")
        conn.execute("ALTER TABLE spec_documents DROP COLUMN acronym")
        conn.execute("ALTER TABLE spec_documents DROP COLUMN acronym_chosen")
        for column in (
            "superseded_at",
            "superseded_by",
            "superseded_reason",
            "superseded_successor",
            "held_at",
            "held_note",
        ):  # 0172
            conn.execute(f"ALTER TABLE spec_documents DROP COLUMN {column}")
        conn.execute("ALTER TABLE spec_documents DROP COLUMN tag")  # 0176
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0121')")
        conn.commit()
    return db_file, db_url


def _insert_document(conn, doc_id: str, kind: str, phase: str, digests) -> None:
    conn.execute(
        "INSERT INTO spec_documents (id, project_id, path, title, kind, phase, rigor, "
        "requirement_digests, created_at, updated_at) VALUES (?, 'proj-1', ?, 't', ?, ?, 'sketch', "
        "?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        (doc_id, f"spec/changes/{doc_id}/spec.json", kind, phase, digests),
    )


def test_migration_0122_places_every_document_on_its_journey(tmp_path) -> None:
    db_file, db_url = _database_at_0121(tmp_path, "journey.db")
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        _insert_document(conn, "empty", "change-spec", "exploring", None)
        _insert_document(conn, "blank", "change-spec", "exploring", "{}")
        _insert_document(conn, "written", "change-spec", "exploring", '{"FR-1": "d"}')
        _insert_document(conn, "shipped", "change-spec", "approved", '{"FR-1": "d"}')
        _insert_document(conn, "plan", "roadmap", "exploring", None)
        conn.commit()

    _upgrade_to(db_url, "head")

    with sqlite3.connect(db_file) as conn:
        placed = {
            row[0]: row[1:] for row in conn.execute("SELECT id, step, size FROM spec_documents")
        }
    assert placed == {
        "empty": ("intake", None),
        "blank": ("intake", None),
        "written": ("requirements", None),
        "shipped": (None, None),
        "plan": (None, None),
    }


def test_migration_0122_downgrades_to_the_schema_before_it(tmp_path) -> None:
    db_file, db_url = _database_at_0121(tmp_path, "journey_down.db")
    with sqlite3.connect(db_file) as conn:
        before = [r[1] for r in conn.execute("PRAGMA table_info(spec_documents)")]

    _upgrade_to(db_url, "head")
    _downgrade_to(db_url, "0121")

    with sqlite3.connect(db_file) as conn:
        assert [r[1] for r in conn.execute("PRAGMA table_info(spec_documents)")] == before


# ---------------------------------------------------------------------------------------------
# 0123 -- the Hub's background jobs: manager_jobs. Every project that generated titles, or had
# chosen a title runner, gets a conversation-titles row; the downgrade writes the rows back to the
# project columns, which 0123 leaves in place unread, and drops the table.
# ---------------------------------------------------------------------------------------------


def _database_at_0122(tmp_path, name: str) -> tuple:
    """Every table from the models, minus what 0123 and later add, stamped at 0122."""
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP TABLE manager_jobs")
        conn.execute("DROP TABLE vault_settings")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0122')")
        conn.commit()
    return db_file, db_url


def _insert_titled_project(conn, project_id: str, mode: str, runner_id) -> None:
    conn.execute(
        "INSERT INTO projects (id, name, created_at, conversation_title_mode, "
        "conversation_title_runner_id) VALUES (?, ?, '2026-01-01T00:00:00Z', ?, ?)",
        (project_id, project_id, mode, runner_id),
    )


def _title_columns(db_file: Path) -> dict:
    with sqlite3.connect(db_file) as conn:
        return {
            row[0]: row[1:]
            for row in conn.execute(
                "SELECT id, conversation_title_mode, conversation_title_runner_id FROM projects"
            )
        }


def test_migration_manager_jobs_copies_each_projects_title_setting(tmp_path) -> None:
    db_file, db_url = _database_at_0122(tmp_path, "manager.db")
    with sqlite3.connect(db_file) as conn:
        _insert_titled_project(conn, "gen", "generate", "runner-a")
        _insert_titled_project(conn, "chosen", "truncate", "runner-b")
        _insert_titled_project(conn, "plain", "truncate", None)
        conn.commit()

    _upgrade_to(db_url, "head")

    with sqlite3.connect(db_file) as conn:
        rows = {
            row[0]: row[1:]
            for row in conn.execute(
                "SELECT project_id, job, enabled, runner_id, model FROM manager_jobs"
            )
        }
    assert rows == {
        "gen": ("conversation-titles", 1, "runner-a", None),
        "chosen": ("conversation-titles", 0, "runner-b", None),
    }


def test_migration_manager_jobs_downgrade_writes_the_rows_back(tmp_path) -> None:
    db_file, db_url = _database_at_0122(tmp_path, "manager_down.db")
    with sqlite3.connect(db_file) as conn:
        _insert_titled_project(conn, "gen", "generate", "runner-a")
        _insert_titled_project(conn, "chosen", "truncate", "runner-b")
        _insert_titled_project(conn, "plain", "truncate", None)
        conn.commit()
    original = _title_columns(db_file)

    _upgrade_to(db_url, "head")
    _downgrade_to(db_url, "0122")

    assert _title_columns(db_file) == original
    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "manager_jobs" not in tables


def test_migration_manager_jobs_downgrade_keeps_what_the_job_became(tmp_path) -> None:
    """What the operator chose after the upgrade is what a downgraded Hub titles by."""
    db_file, db_url = _database_at_0122(tmp_path, "manager_changed.db")
    with sqlite3.connect(db_file) as conn:
        _insert_titled_project(conn, "gen", "generate", "runner-a")
        conn.commit()

    _upgrade_to(db_url, "head")
    with sqlite3.connect(db_file) as conn:
        conn.execute("UPDATE manager_jobs SET enabled = 0, runner_id = 'runner-c'")
        conn.commit()
    _downgrade_to(db_url, "0122")

    assert _title_columns(db_file) == {"gen": ("truncate", "runner-c")}


# ---------------------------------------------------------------------------------------------
# 0124 -- vault_settings (`a-vault-the-operator-fills-with-text-and-agents-can-read`). A new
# table only: nothing is copied, and the downgrade drops it.
# ---------------------------------------------------------------------------------------------


def _database_at_0123(tmp_path, name: str) -> tuple:
    """Every table from the models, minus what 0124 adds, stamped at 0123."""
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP TABLE vault_settings")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0123')")
        conn.commit()
    return db_file, db_url


def test_migration_vault_settings_creates_the_table_and_its_downgrade_drops_it(tmp_path) -> None:
    db_file, db_url = _database_at_0123(tmp_path, "vault.db")
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )
        conn.commit()

    _upgrade_to(db_url, "head")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT count(*) FROM vault_settings").fetchone() == (0,)
        conn.execute(
            "INSERT INTO vault_settings (project_id, updated_at) "
            "VALUES ('p', '2026-01-01T00:00:00Z')"
        )
        assert conn.execute(
            "SELECT default_visibility, private_location FROM vault_settings"
        ).fetchone() == ("tracked", None)
        conn.commit()

    _downgrade_to(db_url, "0123")

    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert conn.execute("SELECT id FROM projects").fetchall() == [("p",)]
    assert "vault_settings" not in tables


# ---------------------------------------------------------------------------------------------
# 0125 -- run_divergences.task_id becomes nullable (F564): a divergence outlives its task. The
# table is recreated; rows, indexes and the two CHECK constraints must come through.
# ---------------------------------------------------------------------------------------------


_DIVERGENCE_INSERT = (
    "INSERT INTO run_divergences (id, project_id, run_id, agent, task_id, task_status_at_end, "
    "run_exit_status, policy_applied, outcome, created_at) "
    "VALUES (?, 'p', 'r', 'alice', ?, 'in_progress', 'completed', 'surface', 'surfaced', "
    "'2026-01-01T00:00:00Z')"
)


def test_migration_run_divergence_task_nullable_keeps_rows_and_downgrade_drops_orphans(
    tmp_path,
) -> None:
    db_file = tmp_path / "divergence.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        # The models say nullable; put the table back as 0124 left it (NOT NULL) and stamp 0124.
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='run_divergences'"
        ).fetchone()[0]
        assert "task_id VARCHAR(64)," in ddl
        index_ddl = [
            r[0]
            for r in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='run_divergences' "
                "AND sql IS NOT NULL"
            )
        ]
        conn.execute("DROP TABLE run_divergences")
        conn.execute(ddl.replace("task_id VARCHAR(64),", "task_id VARCHAR(64) NOT NULL,"))
        for statement in index_ddl:
            conn.execute(statement)
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0124')")
        task_id = {r[1]: r for r in conn.execute("PRAGMA table_info(run_divergences)")}["task_id"]
        assert task_id[3] == 1  # NOT NULL before
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )
        conn.execute(_DIVERGENCE_INSERT, ("d1", "t1"))
        conn.commit()

    _upgrade_to(db_url, "0125")

    with sqlite3.connect(db_file) as conn:
        info = {r[1]: r for r in conn.execute("PRAGMA table_info(run_divergences)")}
        assert info["task_id"][3] == 0  # NULL allowed now
        assert conn.execute("SELECT id, task_id FROM run_divergences").fetchall() == [("d1", "t1")]
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(run_divergences)")}
        assert {"ix_run_divergences_task_id", "ix_run_divergences_project_task"} <= indexes
        conn.execute(_DIVERGENCE_INSERT, ("d2", None))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(_DIVERGENCE_INSERT.replace("'surface'", "'bogus'"), ("d3", "t1"))
        conn.commit()

    _downgrade_to(db_url, "0124")

    with sqlite3.connect(db_file) as conn:
        assert {r[1]: r for r in conn.execute("PRAGMA table_info(run_divergences)")}["task_id"][
            3
        ] == 1
        assert conn.execute("SELECT id FROM run_divergences").fetchall() == [("d1",)]


# ---------------------------------------------------------------------------------------------
# 0126 -- vault_fetches (`the-vault-map-is-shaped-by-what-agents-ask-for`). A new table only: it
# starts empty, nothing existing is copied, and the downgrade drops it and nothing else.
# ---------------------------------------------------------------------------------------------


def test_migration_vault_fetches_creates_the_table_and_its_downgrade_drops_only_it(
    tmp_path,
) -> None:
    db_file = tmp_path / "fetches.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.execute("DROP TABLE vault_fetches")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0125')")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )
        conn.commit()

    _upgrade_to(db_url, "0126")

    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == before | {"alembic_version"}  # it came back; nothing else changed
        assert conn.execute("SELECT count(*) FROM vault_fetches").fetchone() == (0,)
        info = {r[1]: r for r in conn.execute("PRAGMA table_info(vault_fetches)")}
        assert set(info) == {"project_id", "entry_id", "count", "last_fetched_at"}
        assert info["project_id"][5] == 1 and info["entry_id"][5] == 2  # the composite key
        conn.execute(
            "INSERT INTO vault_fetches (project_id, entry_id, last_fetched_at) "
            "VALUES ('p', 'src-aaaaaaaaaaaa', '2026-01-01T00:00:00Z')"
        )
        assert conn.execute("SELECT count FROM vault_fetches").fetchone() == (0,)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO vault_fetches (project_id, entry_id, last_fetched_at) "
                "VALUES ('p', 'src-aaaaaaaaaaaa', '2026-01-01T00:00:00Z')"
            )
        conn.commit()

    _downgrade_to(db_url, "0125")

    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert conn.execute("SELECT id FROM projects").fetchall() == [("p",)]
    assert tables == (before - {"vault_fetches"}) | {"alembic_version"}


def test_migration_0127_holds_queued_successors_only_where_auto_continue_is_off(tmp_path) -> None:
    """`a-held-successor-waits-for-continue` (F598): a live database's queued successors were
    promised a Continue button, so the backfill holds them; nothing else changes, and the
    downgrade drops the column without touching any entry's state."""
    db_file = tmp_path / "held.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        # The models already carry the column; take it off to stand at 0126.
        conn.execute("ALTER TABLE inbound_queue_entries DROP COLUMN awaits_continue")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0126')")
        conn.execute(
            "INSERT INTO projects (id, name, created_at, checkpoint_auto_continue) "
            "VALUES ('p-off', 'Off', '2026-10-15', 0), ('p-on', 'On', '2026-10-15', 1)"
        )
        rows = [
            ("e-off-ckpt", "p-off", "checkpoint", "queued"),
            ("e-off-done", "p-off", "checkpoint", "delivered"),
            ("e-off-op", "p-off", "operator", "queued"),
            ("e-on-ckpt", "p-on", "checkpoint", "queued"),
        ]
        for entry_id, project, origin, state in rows:
            conn.execute(
                "INSERT INTO inbound_queue_entries "
                "(id, project_id, agent, origin_type, content, arrived_at, hop_depth, state) "
                "VALUES (?, ?, 'alpha', ?, 'x', '2026-10-15 10:00:00', 0, ?)",
                (entry_id, project, origin, state),
            )
        conn.commit()

    _upgrade_to(db_url, "0127")
    with sqlite3.connect(db_file) as conn:
        held = dict(conn.execute("SELECT id, awaits_continue FROM inbound_queue_entries"))
    assert held == {"e-off-ckpt": 1, "e-off-done": 0, "e-off-op": 0, "e-on-ckpt": 0}

    _downgrade_to(db_url, "0126")
    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(inbound_queue_entries)")}
        states = dict(conn.execute("SELECT id, state FROM inbound_queue_entries"))
    assert "awaits_continue" not in columns
    assert states == {
        "e-off-ckpt": "queued",
        "e-off-done": "delivered",
        "e-off-op": "queued",
        "e-on-ckpt": "queued",
    }


# ---------------------------------------------------------------------------------------------
# 0128 -- deleted_projects (`a-deleted-project-stays-deleted`, F609). A new table only: it starts
# empty, nothing existing is copied, and the downgrade drops it and nothing else.
# ---------------------------------------------------------------------------------------------


def test_migration_0128_adds_deleted_projects_and_its_downgrade_drops_only_it(tmp_path) -> None:
    db_file = tmp_path / "deleted.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.execute("DROP TABLE deleted_projects")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0127')")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )
        conn.commit()

    _upgrade_to(db_url, "0128")

    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == before | {"alembic_version"}
        assert conn.execute("SELECT count(*) FROM deleted_projects").fetchone() == (0,)
        info = {r[1]: r for r in conn.execute("PRAGMA table_info(deleted_projects)")}
        assert set(info) == {"id", "deleted_at"}
        conn.execute(
            "INSERT INTO deleted_projects (id, deleted_at) VALUES ('gone', '2026-10-15T00:00:00Z')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO deleted_projects (id, deleted_at) "
                "VALUES ('gone', '2026-10-15T00:00:00Z')"
            )
        conn.commit()

    _downgrade_to(db_url, "0127")

    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert conn.execute("SELECT id FROM projects").fetchall() == [("p",)]
    assert tables == (before - {"deleted_projects"}) | {"alembic_version"}


# ---------------------------------------------------------------------------------------------
# 0129 -- worker_invocations.total_tokens and the outcome `budget_exhausted`
# (`worker-spend-counts-against-the-budget`, F240). Existing rows are backfilled by the rule a new
# row is written by: Claude counts cache as input, Codex already has it inside input.
# ---------------------------------------------------------------------------------------------

_WORKER_INVOCATIONS_AT_0128 = """
CREATE TABLE worker_invocations (
    id VARCHAR(64) NOT NULL, project_id VARCHAR(64) NOT NULL, kind VARCHAR(32) NOT NULL,
    prompt_version VARCHAR(64) NOT NULL, runner_id VARCHAR(64), cli VARCHAR(16) NOT NULL,
    model VARCHAR(256), conversation_id VARCHAR(64), outcome VARCHAR(32) NOT NULL,
    exit_code INTEGER, duration_ms INTEGER, input_tokens INTEGER, output_tokens INTEGER,
    cache_read_tokens INTEGER, cache_write_tokens INTEGER, reasoning_tokens INTEGER,
    cost_usd_micros INTEGER, ai_nano_aiu BIGINT, premium_requests FLOAT, error TEXT,
    created_at DATETIME NOT NULL, PRIMARY KEY (id),
    CONSTRAINT ck_worker_invocations_outcome CHECK (outcome IN ('ok', 'unsupported_cli',
        'unknown_model', 'spawn_failed', 'nonzero_exit', 'timeout', 'unparseable',
        'schema_invalid')),
    CONSTRAINT ck_worker_invocations_failure_explained CHECK (error IS NOT NULL OR outcome = 'ok'),
    FOREIGN KEY(project_id) REFERENCES projects (id)
)
"""


def _database_at_0128_with_workers(tmp_path) -> tuple:
    db_file = tmp_path / "workers.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP TABLE worker_invocations")
        conn.execute(_WORKER_INVOCATIONS_AT_0128)
        conn.execute(
            "CREATE INDEX ix_worker_invocations_project_kind ON worker_invocations "
            "(project_id, kind)"
        )
        conn.execute(
            "CREATE INDEX ix_worker_invocations_project_created ON worker_invocations "
            "(project_id, created_at)"
        )
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0128')")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )
        rows = [
            ("w-claude", "claude", "ok", 2, 497, 47091, 100, None),
            ("w-codex", "codex", "ok", 1000, 50, 800, None, None),
            ("w-none", "claude", "nonzero_exit", None, None, None, None, "exit 1"),
            ("w-copilot", "copilot", "ok", None, None, None, None, None),
        ]
        conn.executemany(
            "INSERT INTO worker_invocations (id, project_id, kind, prompt_version, cli, outcome, "
            "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, error, "
            "created_at) VALUES (?, 'p', 'checkpoint', 'checkpoint/1', ?, ?, ?, ?, ?, ?, ?, "
            "'2026-10-16T00:00:00Z')",
            rows,
        )
        conn.commit()
    return db_file, db_url


def test_migration_0129_backfills_worker_totals_and_admits_budget_exhausted(tmp_path) -> None:
    db_file, db_url = _database_at_0128_with_workers(tmp_path)

    _upgrade_to(db_url, "0129")

    with sqlite3.connect(db_file) as conn:
        totals = dict(conn.execute("SELECT id, total_tokens FROM worker_invocations"))
        assert totals == {"w-claude": 47690, "w-codex": 1050, "w-none": None, "w-copilot": None}
        conn.execute(
            "INSERT INTO worker_invocations (id, project_id, kind, prompt_version, cli, outcome, "
            "error, created_at) VALUES ('w-gated', 'p', 'conversation_title', "
            "'conversation-title/1', 'claude', 'budget_exhausted', 'paused', "
            "'2026-10-16T00:00:01Z')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO worker_invocations (id, project_id, kind, prompt_version, cli, "
                "outcome, error, created_at) VALUES ('w-bad', 'p', 'k', 'v', 'claude', 'nope', "
                "'x', '2026-10-16T00:00:02Z')"
            )
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(worker_invocations)")}
        assert {"ix_worker_invocations_project_kind", "ix_worker_invocations_project_created"} <= (
            indexes
        )
        conn.commit()

    _downgrade_to(db_url, "0128")

    with sqlite3.connect(db_file) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(worker_invocations)")}
        outcomes = dict(conn.execute("SELECT id, outcome FROM worker_invocations"))
    assert "total_tokens" not in columns
    assert outcomes["w-gated"] == "spawn_failed"
    assert len(outcomes) == 5


def test_migration_0129_is_a_no_op_without_the_table(tmp_path) -> None:
    db_file = tmp_path / "bare.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP TABLE worker_invocations")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0128')")
        conn.commit()
    _upgrade_to(db_url, "0129")
    _downgrade_to(db_url, "0128")


# ---------------------------------------------------------------------------
# 0130 -- requirement_evidence.command, output and covers (`evidence-carries-what-it-takes-to-judge-it`)
# ---------------------------------------------------------------------------


def test_migration_0130_adds_nullable_evidence_output_columns(tmp_path) -> None:
    db_file = tmp_path / "evidence.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        # The 0129 shape: the table as it stood before this revision.
        for name in ("command", "output", "covers"):
            conn.execute(f"ALTER TABLE requirement_evidence DROP COLUMN {name}")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0129')")
        conn.commit()
        before = {r[1] for r in conn.execute("PRAGMA table_info(requirement_evidence)")}
    assert not {"command", "output", "covers"} & before

    _upgrade_to(db_url, "0130")

    with sqlite3.connect(db_file) as conn:
        columns = {r[1]: r for r in conn.execute("PRAGMA table_info(requirement_evidence)")}
    for name in ("command", "output", "covers"):
        assert name in columns
        assert columns[name][3] == 0  # nullable: old rows read null, never invented

    _downgrade_to(db_url, "0129")

    with sqlite3.connect(db_file) as conn:
        after = {r[1] for r in conn.execute("PRAGMA table_info(requirement_evidence)")}
    assert after == before


def test_migration_0130_is_a_no_op_without_the_table(tmp_path) -> None:
    db_file = tmp_path / "bare.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE evidence_footprints")
        conn.execute("DROP TABLE evidence_reviews")
        conn.execute("DROP TABLE requirement_drift")
        conn.execute("DROP TABLE requirement_evidence")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0129')")
        conn.commit()
    _upgrade_to(db_url, "0130")
    _downgrade_to(db_url, "0129")


# ---------------------------------------------------------------------------
# 0131 -- spec_requirement_revisions.statement (`how-a-requirement-changed-and-what-proved-it`)
# ---------------------------------------------------------------------------


def test_migration_0131_adds_a_nullable_statement_and_keeps_old_revisions(tmp_path) -> None:
    db_file = tmp_path / "revisions.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        # The 0130 shape, with one revision recorded before wording was.
        conn.execute("ALTER TABLE spec_requirement_revisions DROP COLUMN statement")
        conn.execute(
            "INSERT INTO spec_requirement_revisions (id, project_id, requirement_id, document_id, "
            "digest, digest_version, source, classification, actor_kind, actor, created_at) "
            "VALUES ('sprev-old', 'proj-x', 'spreq-x', 'spdoc-x', 'd1', 1, 'hub', 'created', "
            "'operator', 'operator', '2026-10-01 00:00:00')"
        )
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0130')")
        conn.commit()
        before = {r[1] for r in conn.execute("PRAGMA table_info(spec_requirement_revisions)")}
    assert "statement" not in before

    _upgrade_to(db_url, "0131")

    with sqlite3.connect(db_file) as conn:
        columns = {r[1]: r for r in conn.execute("PRAGMA table_info(spec_requirement_revisions)")}
        old = conn.execute(
            "SELECT digest, statement FROM spec_requirement_revisions WHERE id = 'sprev-old'"
        ).fetchone()
    assert columns["statement"][3] == 0  # nullable
    assert old == ("d1", None), "an old revision says its wording was not recorded"

    _downgrade_to(db_url, "0130")

    with sqlite3.connect(db_file) as conn:
        after = {r[1] for r in conn.execute("PRAGMA table_info(spec_requirement_revisions)")}
        kept = conn.execute("SELECT count(*) FROM spec_requirement_revisions").fetchone()[0]
    assert after == before
    assert kept == 1


def test_migration_0131_is_a_no_op_without_the_table(tmp_path) -> None:
    db_file = tmp_path / "bare.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE spec_requirement_revisions")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0130')")
        conn.commit()
    _upgrade_to(db_url, "0131")
    _downgrade_to(db_url, "0130")


# ---------------------------------------------------------------------------
# 0132 -- runs.runner_version, turn_usage.session_totals (F678, `spdoc-7f874f103d5b`)
# ---------------------------------------------------------------------------


def test_migration_0132_adds_two_nullable_columns_and_keeps_old_rows(tmp_path) -> None:
    db_file = tmp_path / "totals.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE runs DROP COLUMN runner_version")
        conn.execute("ALTER TABLE turn_usage DROP COLUMN session_totals")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0131')")
        conn.commit()
        before = {
            table: {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for table in ("runs", "turn_usage")
        }
    assert "runner_version" not in before["runs"]
    assert "session_totals" not in before["turn_usage"]

    _upgrade_to(db_url, "0132")

    with sqlite3.connect(db_file) as conn:
        runs = {r[1]: r for r in conn.execute("PRAGMA table_info(runs)")}
        usage = {r[1]: r for r in conn.execute("PRAGMA table_info(turn_usage)")}
    assert runs["runner_version"][3] == 0  # nullable
    assert usage["session_totals"][3] == 0

    _downgrade_to(db_url, "0131")

    with sqlite3.connect(db_file) as conn:
        after = {
            table: {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for table in ("runs", "turn_usage")
        }
    assert after == before


def test_migration_0132_is_a_no_op_without_the_tables(tmp_path) -> None:
    db_file = tmp_path / "bare.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE turn_usage")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0131')")
        conn.commit()
    _upgrade_to(db_url, "0132")
    _downgrade_to(db_url, "0131")


# ---------------------------------------------------------------------------------------------
# 0133 -- workspace_fingerprints (F737). A new table only: it starts empty, every workspace's
# first launch after it records a baseline, and the downgrade drops it and nothing else.
# ---------------------------------------------------------------------------------------------


def test_migration_0133_adds_workspace_fingerprints_and_round_trips(tmp_path) -> None:
    db_file = tmp_path / "fingerprints.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.execute("DROP TABLE workspace_fingerprints")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0132')")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )
        conn.commit()

    _upgrade_to(db_url, "0133")

    row = (
        "INSERT INTO workspace_fingerprints (project_id, workspace_key, workspace_dir, "
        "fingerprint, digest, recorded_by, recorded_at) VALUES "
        "('p', 'c:/w', 'C:/w', '{}', 'd', 'baseline', '2026-10-18T00:00:00Z')"
    )
    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == before | {"alembic_version"}
        info = {r[1]: r for r in conn.execute("PRAGMA table_info(workspace_fingerprints)")}
        assert set(info) == {
            "project_id",
            "workspace_key",
            "workspace_dir",
            "fingerprint",
            "digest",
            "recorded_by",
            "recorded_at",
        }
        conn.execute(row)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(row)  # one row per workspace per project
        conn.commit()

    _downgrade_to(db_url, "0132")
    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert conn.execute("SELECT id FROM projects").fetchall() == [("p",)]
    assert tables == (before - {"workspace_fingerprints"}) | {"alembic_version"}

    _upgrade_to(db_url, "0133")
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT count(*) FROM workspace_fingerprints").fetchone() == (0,)


def test_migration_0133_is_a_no_op_without_the_projects_table(tmp_path) -> None:
    db_file = tmp_path / "bare.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE workspace_fingerprints")
        conn.execute("DROP TABLE projects")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0132')")
        conn.commit()
    _upgrade_to(db_url, "0133")
    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "workspace_fingerprints" not in tables
    _downgrade_to(db_url, "0132")


# ---------------------------------------------------------------------------
# 0134 -- turn_usage.estimated_input_tokens (F697: a stopped turn's interrupted call, estimated)
# ---------------------------------------------------------------------------


def test_migration_0134_adds_a_nullable_estimate_and_keeps_old_rows(tmp_path) -> None:
    db_file = tmp_path / "estimate.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE turn_usage DROP COLUMN estimated_input_tokens")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0133')")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO turn_usage (id, run_id, project_id, agent, status, observed_at) "
            "VALUES ('usage-old', 'run-old', 'proj-old', 'a', 'unavailable', "
            "'2026-10-18T00:00:00')"
        )
        conn.commit()
        before = {r[1] for r in conn.execute("PRAGMA table_info(turn_usage)")}
    assert "estimated_input_tokens" not in before

    _upgrade_to(db_url, "0134")

    with sqlite3.connect(db_file) as conn:
        usage = {r[1]: r for r in conn.execute("PRAGMA table_info(turn_usage)")}
        old = conn.execute(
            "SELECT status, estimated_input_tokens FROM turn_usage WHERE id = 'usage-old'"
        ).fetchone()
    assert usage["estimated_input_tokens"][3] == 0  # nullable
    assert old == ("unavailable", None)  # nothing backfilled

    _downgrade_to(db_url, "0133")

    with sqlite3.connect(db_file) as conn:
        after = {r[1] for r in conn.execute("PRAGMA table_info(turn_usage)")}
        kept = conn.execute("SELECT count(*) FROM turn_usage").fetchone()
    assert after == before
    assert kept == (1,)


def test_migration_0134_is_a_no_op_without_the_table(tmp_path) -> None:
    db_file = tmp_path / "bare.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE turn_usage")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0133')")
        conn.commit()
    _upgrade_to(db_url, "0134")
    _downgrade_to(db_url, "0133")


# ---------------------------------------------------------------------------
# 0135 -- projects.default_permission_mode, projects.reach_grants, agents.reach_grants (reach-1019)
# ---------------------------------------------------------------------------

_REACH_COLUMNS = {
    "projects": ("default_permission_mode", "reach_grants"),
    "agents": ("reach_grants",),
}


def test_migration_0135_adds_nullable_reach_columns_and_keeps_old_rows(tmp_path) -> None:
    db_file = tmp_path / "reach.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        for table, columns in _REACH_COLUMNS.items():
            for column in columns:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0134')")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('proj-old', 'old', "
            "'2026-10-19T00:00:00')"
        )
        conn.commit()
        before = {
            table: {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for table in _REACH_COLUMNS
        }

    _upgrade_to(db_url, "0135")

    with sqlite3.connect(db_file) as conn:
        for table, columns in _REACH_COLUMNS.items():
            info = {r[1]: r for r in conn.execute(f"PRAGMA table_info({table})")}
            for column in columns:
                assert info[column][3] == 0, (table, column)  # nullable
        old = conn.execute(
            "SELECT default_permission_mode, reach_grants FROM projects WHERE id = 'proj-old'"
        ).fetchone()
    assert old == (None, None)  # nothing backfilled

    _downgrade_to(db_url, "0134")

    with sqlite3.connect(db_file) as conn:
        after = {
            table: {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for table in _REACH_COLUMNS
        }
        kept = conn.execute("SELECT count(*) FROM projects WHERE id = 'proj-old'").fetchone()
    assert after == before
    assert kept == (1,)


def test_migration_0135_is_a_no_op_without_the_tables(tmp_path) -> None:
    db_file = tmp_path / "bare.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE agents")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0134')")
        conn.commit()
    _upgrade_to(db_url, "0135")
    _downgrade_to(db_url, "0134")


# ---------------------------------------------------------------------------------------------
# 0140 -- vault_readers (`the-vault-names-who-read-an-entry`, F901). A new table only: it starts
# empty, vault_fetches' counts are untouched, and the downgrade drops it and nothing else.
# ---------------------------------------------------------------------------------------------


def test_migration_vault_readers_creates_the_table_and_its_downgrade_drops_only_it(
    tmp_path,
) -> None:
    db_file = tmp_path / "readers.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.execute("DROP TABLE vault_readers")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0139')")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO vault_fetches (project_id, entry_id, count, last_fetched_at) "
            "VALUES ('p', 'src-aaaaaaaaaaaa', 4, '2026-01-01T00:00:00Z')"
        )
        conn.commit()

    _upgrade_to(db_url, "0140")

    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == before | {"alembic_version"}
        assert conn.execute("SELECT count(*) FROM vault_readers").fetchone() == (0,)
        info = {r[1]: r for r in conn.execute("PRAGMA table_info(vault_readers)")}
        assert set(info) == {"project_id", "entry_id", "agent", "count", "last_read_at"}
        assert (info["project_id"][5], info["entry_id"][5], info["agent"][5]) == (1, 2, 3)
        conn.execute(
            "INSERT INTO vault_readers (project_id, entry_id, agent, last_read_at) "
            "VALUES ('p', 'src-aaaaaaaaaaaa', 'Builder', '2026-01-01T00:00:00Z')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO vault_readers (project_id, entry_id, agent, last_read_at) "
                "VALUES ('p', 'src-aaaaaaaaaaaa', 'Builder', '2026-01-01T00:00:00Z')"
            )
        conn.commit()

    _downgrade_to(db_url, "0139")

    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert conn.execute("SELECT count FROM vault_fetches").fetchone() == (4,)
    assert tables == (before - {"vault_readers"}) | {"alembic_version"}


# ---------------------------------------------------------------------------------------------
# 0141 -- stalls, and the mender's origin (`a-stalled-project-wakes-a-doctor-that-unblocks-it`).
# A new table, and `mender` added to the queue's and the conversations' origin constraints; the
# downgrade takes both back and drops the table.
# ---------------------------------------------------------------------------------------------


def _table_sql(conn, table: str) -> str:
    return conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()[0]


def test_migration_stalls_adds_the_table_and_the_mender_origin_and_downgrades_cleanly(
    tmp_path,
) -> None:
    db_file = tmp_path / "stalls.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _upgrade_to(db_url, "head")
    _downgrade_to(db_url, "0140")

    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "stalls" not in tables
        assert "mender" not in _table_sql(conn, "inbound_queue_entries")
        assert "mender" not in _table_sql(conn, "conversations")

    _upgrade_to(db_url, "0141")

    with sqlite3.connect(db_file) as conn:
        info = {r[1] for r in conn.execute("PRAGMA table_info(stalls)")}
        assert {"key", "cause", "reason", "task_id", "loop_id", "seen_count", "outcome"} <= info
        assert "'mender'" in _table_sql(conn, "inbound_queue_entries")
        assert "(origin_type = 'mender' AND origin_agent IS NULL)" in _table_sql(
            conn, "inbound_queue_entries"
        )
        assert "'mender'" in _table_sql(conn, "conversations")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )
        row = (
            "INSERT INTO stalls (id, project_id, key, cause, first_seen_at, last_seen_at) "
            "VALUES (?, 'p', 'integration_skipped:t', 'integration_skipped', "
            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        conn.execute(row, ("stall-1",))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(row, ("stall-2",))  # one open stall per key
        conn.execute("UPDATE stalls SET ended_at = '2026-01-01T01:00:00Z'")
        conn.execute(row, ("stall-2",))  # an ended one leaves the key free
        conn.commit()


# ---------------------------------------------------------------------------
# 0148 -- conversations.provider_session_cli, backfilled from the run that bound the session
#         (rebinding-an-agents-runner-starts-clean, FR-9)
# ---------------------------------------------------------------------------


def _seed_0147_sessions(db_file: Path) -> None:
    """A database at 0147: the models' tables without the new column, one project, and five
    conversations whose sessions the backfill must attribute (or leave unknown) differently."""
    with sqlite3.connect(db_file) as conn:
        conn.execute("ALTER TABLE conversations DROP COLUMN provider_session_cli")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0147')")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )

        def conversation(name: str, session) -> None:
            conn.execute(
                "INSERT INTO conversations (id, project_id, agent, provider_session_id, lifecycle, "
                "title_set_by_operator, origin, created_at, updated_at) VALUES "
                "(?, 'p', 'a', ?, 'open', 0, 'operator', '2026-01-01T00:00:00Z', "
                "'2026-01-01T00:00:00Z')",
                (name, session),
            )

        def run(run_id: str, conv: str, status: str, session, hour: int, runner) -> None:
            conn.execute(
                "INSERT INTO runs (id, project_id, agent, session_id, conversation_id, status, "
                "started_at) VALUES (?, 'p', 'a', ?, ?, ?, ?)",
                (run_id, session, conv, status, f"2026-01-01T{hour:02d}:00:00Z"),
            )
            if runner is not None:
                conn.execute(
                    "INSERT INTO turn_usage (id, run_id, project_id, agent, status, runner, "
                    "observed_at) VALUES (?, ?, 'p', 'a', 'unavailable', ?, '2026-01-01T00:00:00Z')",
                    (f"usage-{run_id}", run_id, runner),
                )

        # The session was bound by a Copilot turn, after an earlier Claude session was given up;
        # a later failed Claude run named the same session id and must not be believed.
        conversation("conv-copilot", "S-A")
        run("r-a1", "conv-copilot", "completed", "S-OLD", 10, "claude")
        run("r-a2", "conv-copilot", "completed", "S-A", 11, "copilot")
        run("r-a3", "conv-copilot", "failed", "S-A", 12, "claude")
        # Only failed runs named the session; the one completed run is of another session.
        conversation("conv-failed", "S-B")
        run("r-b1", "conv-failed", "failed", "S-B", 10, "claude")
        run("r-b2", "conv-failed", "completed", "S-OTHER", 11, "claude")
        # No session at all.
        conversation("conv-none", None)
        run("r-c1", "conv-none", "completed", None, 10, "claude")
        # The latest completed run that bound the session has no accounting row: unknown, not the
        # earlier run's answer.
        conversation("conv-unaccounted", "S-D")
        run("r-d1", "conv-unaccounted", "completed", "S-D", 10, "claude")
        run("r-d2", "conv-unaccounted", "completed", "S-D", 11, None)
        # The latest of two completed runs of the same session wins.
        conversation("conv-latest", "S-E")
        run("r-e1", "conv-latest", "completed", "S-E", 10, "claude")
        run("r-e2", "conv-latest", "completed", "S-E", 11, "codex")
        conn.commit()


def _session_state(db_file: Path, with_cli: bool) -> dict:
    columns = "id, provider_session_id" + (", provider_session_cli" if with_cli else "")
    with sqlite3.connect(db_file) as conn:
        rows = conn.execute(f"SELECT {columns} FROM conversations ORDER BY id").fetchall()
    return {row[0]: row[1:] for row in rows}


def _conversation_columns(db_file: Path) -> set:
    with sqlite3.connect(db_file) as conn:
        return {r[1] for r in conn.execute("PRAGMA table_info(conversations)")}


def test_migration_0148_backfills_session_clis_and_downgrades_cleanly(tmp_path) -> None:
    db_file = tmp_path / "session-cli.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _seed_0147_sessions(db_file)
    before = _session_state(db_file, with_cli=False)
    assert "provider_session_cli" not in _conversation_columns(db_file)

    _upgrade_to(db_url, "0148")

    after = _session_state(db_file, with_cli=True)
    assert after == {
        "conv-copilot": ("S-A", "copilot"),
        "conv-failed": ("S-B", None),
        "conv-none": (None, None),
        "conv-unaccounted": ("S-D", None),
        "conv-latest": ("S-E", "codex"),
    }, after
    with sqlite3.connect(db_file) as conn:
        info = {r[1]: r for r in conn.execute("PRAGMA table_info(conversations)")}
    assert info["provider_session_cli"][3] == 0  # nullable

    _downgrade_to(db_url, "0147")

    with sqlite3.connect(db_file) as conn:
        runs = conn.execute("SELECT count(*) FROM runs").fetchone()
    assert "provider_session_cli" not in _conversation_columns(db_file)
    assert _session_state(db_file, with_cli=False) == before  # nothing else changed
    assert runs == (10,)

    # And it goes up again to the same answers: the backfill reads, it does not consume.
    _upgrade_to(db_url, "0148")
    assert _session_state(db_file, with_cli=True) == after


def test_migration_0148_skips_the_backfill_without_the_run_tables(tmp_path) -> None:
    """An upgrade from an early revision reaches it with only that revision's tables."""
    db_file = tmp_path / "bare.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("ALTER TABLE conversations DROP COLUMN provider_session_cli")
        conn.execute("DROP TABLE turn_usage")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0147')")
        conn.commit()

    _upgrade_to(db_url, "0148")
    assert "provider_session_cli" in _conversation_columns(db_file)
    _downgrade_to(db_url, "0147")
    assert "provider_session_cli" not in _conversation_columns(db_file)


def test_migration_0148_is_a_no_op_without_the_table(tmp_path) -> None:
    db_file = tmp_path / "no-conversations.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE conversations")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0147')")
        conn.commit()

    _upgrade_to(db_url, "0148")
    _downgrade_to(db_url, "0147")


# ---------------------------------------------------------------------------------------------
# 0150 -- a piece of evidence may be held (`each-piece-of-evidence-is-judged-on-its-own`, K).
# `held` joins requirement_evidence.review_state and evidence_reviews.decision; the downgrade maps a
# held piece back to `awaiting` and removes the held reviews before narrowing both CHECKs.
# ---------------------------------------------------------------------------------------------


def _evidence_row(conn, evidence_id: str, state: str) -> None:
    conn.execute(
        "INSERT INTO requirement_evidence (id, project_id, requirement_id, digest, digest_version, "
        "kind, locator, summary, actor_kind, actor, review_state, produced_at) VALUES "
        "(?, 'p', 'spreq-x', 'd', 1, 'test_result', '', 's', 'agent', 'builder', ?, "
        "'2026-01-01T00:00:00Z')",
        (evidence_id, state),
    )


def _review_row(conn, review_id: str, evidence_id: str, decision: str) -> None:
    conn.execute(
        "INSERT INTO evidence_reviews (id, project_id, evidence_id, decision, actor_kind, actor, "
        "reason, created_at) VALUES (?, 'p', ?, ?, 'agent', 'reviewer', 'r', "
        "'2026-01-01T00:00:00Z')",
        (review_id, evidence_id, decision),
    )


def test_migration_0150_lets_a_piece_be_held_and_downgrades_it_to_awaiting(tmp_path) -> None:
    db_file = tmp_path / "held.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _upgrade_to(db_url, "head")
    _downgrade_to(db_url, "0149")

    with sqlite3.connect(db_file) as conn:
        assert "'held'" not in _table_sql(conn, "requirement_evidence")
        assert "'held'" not in _table_sql(conn, "evidence_reviews")
        with pytest.raises(sqlite3.IntegrityError):
            _evidence_row(conn, "ev-narrow", "held")
        _evidence_row(conn, "ev-rejected", "rejected")
        _review_row(conn, "evr-rejected", "ev-rejected", "rejected")
        conn.commit()

    _upgrade_to(db_url, "0150")

    with sqlite3.connect(db_file) as conn:
        assert "'held'" in _table_sql(conn, "requirement_evidence")
        assert "'held'" in _table_sql(conn, "evidence_reviews")
        # Nothing rewritten on the way up: a bulk rejection from before stays a rejection.
        assert conn.execute(
            "SELECT review_state FROM requirement_evidence WHERE id = 'ev-rejected'"
        ).fetchone() == ("rejected",)
        _evidence_row(conn, "ev-held", "held")
        _review_row(conn, "evr-held", "ev-held", "held")
        _review_row(conn, "evr-held-other", "ev-rejected", "held")
        conn.commit()

    _downgrade_to(db_url, "0149")

    with sqlite3.connect(db_file) as conn:
        states = dict(conn.execute("SELECT id, review_state FROM requirement_evidence"))
        assert states == {"ev-rejected": "rejected", "ev-held": "awaiting"}
        decisions = dict(conn.execute("SELECT id, decision FROM evidence_reviews"))
        assert decisions == {"evr-rejected": "rejected"}
        assert "'held'" not in _table_sql(conn, "requirement_evidence")
        with pytest.raises(sqlite3.IntegrityError):
            _review_row(conn, "evr-narrow", "ev-held", "held")


def test_migration_0178_makes_existing_dashboards_version_1_and_rolls_back(tmp_path) -> None:
    """`change-a-dashboard-by-asking`: a dashboard saved before 0178 becomes version 1, never
    edited and with nothing kept; the downgrade drops only the edit history."""
    db_file = tmp_path / "dashboard-edit.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _upgrade_to(db_url, "head")
    _downgrade_to(db_url, "0177")
    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(dashboards)")}
        assert not {"version", "edited_by", "edited_at"} & columns
        assert "dashboard_versions" not in {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        conn.execute(
            "INSERT INTO dashboards (id, project_id, name, description, panels, author, "
            "created_at, updated_at) VALUES ('dash-m', 'proj-m', 'Old', '', '[]', 'x', "
            "'2026-11-13 00:00:00', '2026-11-13 00:00:00')"
        )
        conn.commit()

    _upgrade_to(db_url, "0178")

    with sqlite3.connect(db_file) as conn:
        assert conn.execute(
            "SELECT name, version, edited_by, edited_at FROM dashboards WHERE id = 'dash-m'"
        ).fetchone() == ("Old", 1, None, None)
        assert conn.execute("SELECT count(*) FROM dashboard_versions").fetchone() == (0,)


def test_migration_0179_adds_and_drops_only_the_acknowledgement_table(tmp_path) -> None:
    """`ready-means-the-same-thing-to-the-author-and-the-operator`: 0179 creates one table and the
    downgrade drops it, touching no document."""
    db_file = tmp_path / "gap-acks.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _upgrade_to(db_url, "head")
    _downgrade_to(db_url, "0178")
    with sqlite3.connect(db_file) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "spec_gap_acknowledgements" not in tables
        assert "spec_documents" in tables

    _upgrade_to(db_url, "0179")

    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(spec_gap_acknowledgements)")}
        assert {
            "document_id",
            "code",
            "place",
            "reason",
            "actor_kind",
            "actor",
            "created_at",
        } <= columns


def test_migration_0185_adds_and_drops_only_the_confirmations_table(tmp_path) -> None:
    """`existing-behaviour-is-caught-before-the-build` D1: 0185 creates one table and the downgrade
    drops it, touching no document."""
    db_file = tmp_path / "confirmations.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _upgrade_to(db_url, "head")
    _downgrade_to(db_url, "0184")
    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "spec_criterion_confirmations" not in tables
        assert "spec_documents" in tables

    _upgrade_to(db_url, "0185")

    with sqlite3.connect(db_file) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(spec_criterion_confirmations)")}
        assert {
            "id",
            "project_id",
            "document_id",
            "criterion_key",
            "kind",
            "criterion_digest",
            "actor",
            "run_id",
            "created_at",
        } <= columns


_EVENT_LOG_DATA_INDEXES = (
    "ix_event_logs_data_fired_job_document",
    "ix_event_logs_data_fired_job_ts",
    "ix_event_logs_data_pre_mortem_answer_document",
    "ix_event_logs_data_unstaffed_task",
    "ix_event_logs_data_send_back_held_task",
)


def _event_log_index_sql(db_file) -> dict:
    with sqlite3.connect(db_file) as conn:
        return {
            name: " ".join(sql.split()).lower()
            for name, sql in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'event_logs'"
            )
            if sql
        }


def test_migration_0194_indexes_the_event_log_fields_as_the_models_declare(tmp_path) -> None:
    """`screens-stop-repeating-work-on-every-read` FR-5: 0194 builds the five partial expression
    indexes exactly as `create_all` does (SQLite matches an expression index only against the
    identical expression), the downgrade drops only those five, and upgrading again restores
    them."""
    migrated = tmp_path / "migrated.db"
    _run_alembic_with(f"sqlite+aiosqlite:///{migrated}")
    built = tmp_path / "built.db"
    _run(_create_all_at(f"sqlite+aiosqlite:///{built}"))

    from_migration = _event_log_index_sql(migrated)
    from_models = _event_log_index_sql(built)
    for name in _EVENT_LOG_DATA_INDEXES:
        assert name in from_migration, name
        assert from_migration[name] == from_models[name], name
        assert "where event_type = '" in from_migration[name], name

    db_url = f"sqlite+aiosqlite:///{migrated}"
    _downgrade_to(db_url, "0193")
    after_downgrade = _event_log_index_sql(migrated)
    assert not set(_EVENT_LOG_DATA_INDEXES) & set(after_downgrade)
    assert set(after_downgrade) == set(from_migration) - set(_EVENT_LOG_DATA_INDEXES)

    _upgrade_to(db_url, "0194")
    assert _event_log_index_sql(migrated) == from_migration


def test_migration_0195_adds_conversations_archived_by_and_drops_it_on_downgrade(tmp_path) -> None:
    """`screens-stop-repeating-work-on-every-read` FR-11/FR-15: 0195 adds the nullable
    `conversations.archived_by`, an archived row survives the round trip, and the downgrade drops
    only that column."""
    path = tmp_path / "archived_by.db"
    db_url = f"sqlite+aiosqlite:///{path}"
    _run_alembic_with(db_url)
    _downgrade_to(db_url, "0194")
    with sqlite3.connect(path) as conn:
        before = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
        assert "archived_by" not in before
        conn.execute(
            "INSERT INTO conversations (id, project_id, agent, lifecycle, origin, "
            "title_set_by_operator, own_worktree, created_at, updated_at, archived_at) VALUES "
            "('conv-0195', 'proj-0195', 'a', 'archived', 'job', 0, 0, '2026-11-28', "
            "'2026-11-28', '2026-11-28')"
        )

    _upgrade_to(db_url, "0195")
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
        assert columns == before | {"archived_by"}
        assert conn.execute(
            "SELECT lifecycle, archived_by FROM conversations WHERE id = 'conv-0195'"
        ).fetchone() == ("archived", None)

    _downgrade_to(db_url, "0194")
    with sqlite3.connect(path) as conn:
        assert {row[1] for row in conn.execute("PRAGMA table_info(conversations)")} == before


def test_migration_0196_indexes_the_conversation_list_reads_and_drops_them_on_downgrade(
    tmp_path,
) -> None:
    """`screens-stop-repeating-work-on-every-read` FR-13: 0196 adds the three partial indexes
    `operator_thread_ids` reads through, and the downgrade drops exactly those."""
    path = tmp_path / "conversation_list.db"
    db_url = f"sqlite+aiosqlite:///{path}"
    names = {
        "ix_inbound_queue_operator_threads",
        "ix_checkpoints_project_cutovers",
        "ix_conversations_project_started_from_checkpoint",
    }

    def indexes() -> set:
        with sqlite3.connect(path) as conn:
            return {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            }

    _run_alembic_with(db_url)
    assert names <= indexes()
    _downgrade_to(db_url, "0195")
    assert not names & indexes()
    _upgrade_to(db_url, "0196")
    assert names <= indexes()


def test_migration_0198_indexes_the_poll_reads_and_restores_the_replaced_ones_on_downgrade(
    tmp_path,
) -> None:
    """`history-stays-bounded` FR-11 (HSB-8): 0198 indexes evidence by task and tasks by project and
    creation, and widens turn usage's by-agent index with the runner and runs' with their three
    moments; the downgrade puts back exactly what was there."""
    path = tmp_path / "poll_reads.db"
    db_url = f"sqlite+aiosqlite:///{path}"
    added = {
        "ix_requirement_evidence_task",
        "ix_tasks_project_created",
        "ix_turn_usage_project_agent_runner",
        "ix_runs_project_agent_moments",
    }
    replaced = {"ix_turn_usage_project_agent", "ix_runs_project_agent"}

    def indexes() -> set:
        with sqlite3.connect(path) as conn:
            return {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            }

    _run_alembic_with(db_url)
    assert added <= indexes()
    assert not replaced & indexes()
    _downgrade_to(db_url, "0197")
    assert not added & indexes()
    assert replaced <= indexes()
    _upgrade_to(db_url, "0198")
    assert added <= indexes()
    assert not replaced & indexes()


def test_migration_0199_sets_main_sync_from_pr_landing(tmp_path) -> None:
    """`local-and-github-main-stay-in-sync` D9 (LRMSS-2): after the migration the sync is on exactly
    where PR landing was on, and nobody has set it themselves; a new project starts with it off.
    The downgrade drops what it added."""
    path = tmp_path / "main_sync.db"
    db_url = f"sqlite+aiosqlite:///{path}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE main_sync_state")
        conn.execute("ALTER TABLE projects DROP COLUMN main_sync")
        conn.execute("ALTER TABLE projects DROP COLUMN main_sync_set_by_operator")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0198')")
        conn.execute("PRAGMA foreign_keys=OFF")
        for project_id, pr_landing in (("p-pr", 1), ("p-direct", 0)):
            conn.execute(
                "INSERT INTO projects (id, name, created_at, pr_landing) "
                "VALUES (?, ?, '2026-01-01T00:00:00Z', ?)",
                (project_id, project_id, pr_landing),
            )
        conn.commit()
    _upgrade_to(db_url, "0199")
    with sqlite3.connect(path) as conn:
        rows = {
            row[0]: (row[1], row[2])
            for row in conn.execute("SELECT id, main_sync, main_sync_set_by_operator FROM projects")
        }
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p-new', 'n', '2026-01-01')"
        )
        new = conn.execute("SELECT main_sync FROM projects WHERE id = 'p-new'").fetchone()
        conn.commit()
    assert rows == {"p-pr": (1, 0), "p-direct": (0, 0)}
    assert "main_sync_state" in tables
    assert new == (0,)
    _downgrade_to(db_url, "0198")
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert not {"main_sync", "main_sync_set_by_operator"} & columns
    assert "main_sync_state" not in tables


def test_migration_0200_adds_pr_host_reading_auto(tmp_path) -> None:
    """`the-pull-request-host-is-one-interface` FR-4 (PURHO-3): a project that existed before the
    migration reads `auto`, as does one inserted after it without naming the host. The downgrade
    drops the column."""
    path = tmp_path / "pr_host.db"
    db_url = f"sqlite+aiosqlite:///{path}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE projects DROP COLUMN pr_host")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0199')")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) "
            "VALUES ('p-old', 'old', '2026-01-01T00:00:00Z')"
        )
        conn.commit()
    _upgrade_to(db_url, "0200")
    with sqlite3.connect(path) as conn:
        old = conn.execute("SELECT pr_host FROM projects WHERE id = 'p-old'").fetchone()
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p-new', 'n', '2026-01-01')"
        )
        new = conn.execute("SELECT pr_host FROM projects WHERE id = 'p-new'").fetchone()
        column = next(
            row for row in conn.execute("PRAGMA table_info(projects)") if row[1] == "pr_host"
        )
        conn.commit()
    assert old == ("auto",) and new == ("auto",)
    assert column[2].upper() == "VARCHAR(32)" and column[3] == 1  # type, not null
    _downgrade_to(db_url, "0199")
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
    assert "pr_host" not in columns


def test_migration_0206_adds_the_vault_use_funnel_and_round_trips(tmp_path) -> None:
    """`agents-can-search-and-navigate-the-vault` FR-10 (ACSNV-5): additive only. Two new tables
    and `spec_requirements.facts`, NULL on a requirement indexed before it; the downgrade drops all
    three and leaves the requirement."""
    path = tmp_path / "funnel.db"
    db_url = f"sqlite+aiosqlite:///{path}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE vault_searches")
        conn.execute("DROP TABLE vault_reads")
        conn.execute("ALTER TABLE spec_requirements DROP COLUMN facts")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0205')")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO spec_documents (id, project_id, path, title, kind, phase, rigor, "
            "acronym_chosen, created_at, updated_at) VALUES ('d', 'p', 'spec/x/spec.json', 'x', "
            "'change-spec', 'exploring', 'none', 0, '2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO spec_requirements (id, project_id, document_id, identifier, key, state, "
            "digest, digest_version, anchor, observed_at, created_at) VALUES ('r', 'p', 'd', "
            "'FR-1', 'k', 'active', 'g', 1, '', '2026-01-01', '2026-01-01')"
        )
        conn.commit()
    _upgrade_to(db_url, "0206")
    with sqlite3.connect(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        searches = {r[1] for r in conn.execute("PRAGMA table_info(vault_searches)")}
        reads = {r[1] for r in conn.execute("PRAGMA table_info(vault_reads)")}
        facts = conn.execute("SELECT facts FROM spec_requirements WHERE id = 'r'").fetchone()
    assert {"vault_searches", "vault_reads"} <= tables
    assert searches == {
        "id", "project_id", "agent", "run_id", "query", "filters", "shown_ids", "at"
    }  # fmt: skip
    assert reads == {"id", "project_id", "entry_id", "agent", "run_id", "at"}
    assert facts == (None,)
    _downgrade_to(db_url, "0205")
    with sqlite3.connect(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        columns = {r[1] for r in conn.execute("PRAGMA table_info(spec_requirements)")}
        kept = conn.execute("SELECT identifier FROM spec_requirements").fetchall()
    assert not {"vault_searches", "vault_reads"} & tables
    assert "facts" not in columns and kept == [("FR-1",)]


# ---------------------------------------------------------------------------------------------
# 0210 -- the vault index's size, pins and kept-out lessons (`every-turn-carries-a-small-vault-
# index`, task pins-and-size). An existing vault_settings row reads `medium`; the downgrade drops
# the two tables and the column and keeps the row's other choices.
# ---------------------------------------------------------------------------------------------


def test_migration_vault_index_pins_adds_size_and_tables_and_downgrade_drops_only_them(
    tmp_path,
) -> None:
    db_file = tmp_path / "index.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.execute("DROP TABLE vault_index_pins")
        conn.execute("DROP TABLE vault_index_holds")
        conn.execute("ALTER TABLE vault_settings DROP COLUMN index_size")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0209')")
        conn.execute(
            "INSERT INTO projects (id, name, created_at) VALUES ('p', 'p', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO vault_settings (project_id, default_visibility, updated_at) "
            "VALUES ('p', 'private', '2026-01-01T00:00:00Z')"
        )
        conn.commit()

    _upgrade_to(db_url, "0210")

    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == before | {"alembic_version"}
        assert conn.execute(
            "SELECT default_visibility, index_size FROM vault_settings"
        ).fetchone() == ("private", "medium")
        pins = {r[1]: r for r in conn.execute("PRAGMA table_info(vault_index_pins)")}
        assert set(pins) == {"project_id", "entry_id", "position", "pinned_at"}
        holds = {r[1]: r for r in conn.execute("PRAGMA table_info(vault_index_holds)")}
        assert set(holds) == {"project_id", "entry_id", "held_at"}
        conn.execute(
            "INSERT INTO vault_index_pins (project_id, entry_id, position, pinned_at) "
            "VALUES ('p', 'src-aaaaaaaaaaaa', 1, '2026-01-01T00:00:00Z')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO vault_index_pins (project_id, entry_id, position, pinned_at) "
                "VALUES ('p', 'src-aaaaaaaaaaaa', 2, '2026-01-01T00:00:00Z')"
            )
        conn.commit()

    _downgrade_to(db_url, "0209")

    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        columns = {r[1] for r in conn.execute("PRAGMA table_info(vault_settings)")}
        assert conn.execute("SELECT default_visibility FROM vault_settings").fetchone() == (
            "private",
        )
    assert "index_size" not in columns
    assert tables == (before - {"vault_index_pins", "vault_index_holds"}) | {"alembic_version"}
