"""A write transaction holding SQLite's write lock over the threshold is logged with its origin (F1215).

On :8000 on 2026-11-29 a run's end was lost to `database is locked`, and nothing recorded which
write held the lock. These build their own engine the way the Hub does (`engine.make_engine`), so
the hook under test is the one production installs.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest
from sqlalchemy import text

from hub.db import engine as engine_module
from hub.db import lock_holds

HUB_ROOT = str(Path(__file__).resolve().parents[1])


@pytest.fixture
async def eng(tmp_path, monkeypatch):
    monkeypatch.setattr(lock_holds, "SLOW_LOCK_HOLD_SECONDS", 0.2)
    # Count this file's frames as the Hub's, so the origin can name the function below.
    monkeypatch.setattr(lock_holds, "_HUB_DIR", HUB_ROOT)
    built = engine_module.make_engine(f"sqlite+aiosqlite:///{(tmp_path / 'hub.db').as_posix()}")
    async with built.begin() as conn:
        await conn.execute(text("CREATE TABLE t (x INTEGER)"))
    yield built
    await built.dispose()


def _slow_lines(caplog):
    return [r.getMessage() for r in caplog.records if "Slow database write" in r.getMessage()]


async def a_write_that_sleeps_holding_the_lock(eng, seconds):
    async with eng.connect() as conn:
        await conn.execute(text("INSERT INTO t VALUES (1)"))
        await conn.execute(text("INSERT INTO t VALUES (2)"))
        await asyncio.sleep(seconds)
        await conn.commit()


async def test_a_slow_write_is_logged_with_the_code_that_held_the_lock(eng, caplog):
    caplog.set_level(logging.WARNING, logger="hub.db.lock_holds")

    await a_write_that_sleeps_holding_the_lock(eng, 0.3)

    [line] = _slow_lines(caplog)
    assert "a_write_that_sleeps_holding_the_lock" in line
    assert "2 write(s), ended by commit" in line
    assert "INSERT INTO t VALUES (1)" in line


async def test_a_slow_rollback_is_logged_too(eng, caplog):
    caplog.set_level(logging.WARNING, logger="hub.db.lock_holds")

    async with eng.connect() as conn:
        await conn.execute(text("INSERT INTO t VALUES (1)"))
        await asyncio.sleep(0.3)
        await conn.rollback()

    [line] = _slow_lines(caplog)
    assert "ended by rollback" in line


async def test_a_fast_write_logs_nothing(eng, caplog):
    caplog.set_level(logging.WARNING, logger="hub.db.lock_holds")

    await a_write_that_sleeps_holding_the_lock(eng, 0)

    assert _slow_lines(caplog) == []


async def test_a_slow_read_holds_no_write_lock_and_logs_nothing(eng, caplog):
    """A read takes no write lock, however long its transaction stays open."""
    caplog.set_level(logging.WARNING, logger="hub.db.lock_holds")

    async with eng.connect() as conn:
        await conn.execute(text("SELECT count(*) FROM t"))
        await asyncio.sleep(0.3)
        await conn.commit()

    assert _slow_lines(caplog) == []


async def test_the_hold_starts_again_with_each_transaction(eng, caplog):
    """A connection's second transaction is timed from its own first write, not the first's."""
    caplog.set_level(logging.WARNING, logger="hub.db.lock_holds")

    async with eng.connect() as conn:
        await conn.execute(text("INSERT INTO t VALUES (1)"))
        await conn.commit()
        await asyncio.sleep(0.3)
        await conn.execute(text("INSERT INTO t VALUES (2)"))
        await conn.commit()

    assert _slow_lines(caplog) == []


async def a_session_write_that_sleeps(eng):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    async with async_sessionmaker(eng)() as session:
        await session.execute(text("UPDATE t SET x = 3"))
        await asyncio.sleep(0.3)
        await session.commit()


async def test_a_slow_session_write_names_the_function_that_committed(eng, caplog):
    """The Hub's usual path: an `AsyncSession`, whose commit runs in SQLAlchemy's greenlet."""
    caplog.set_level(logging.WARNING, logger="hub.db.lock_holds")

    await a_session_write_that_sleeps(eng)

    [line] = _slow_lines(caplog)
    assert line.index("a_session_write_that_sleeps") < line.index(
        "test_a_slow_session_write_names_the_function_that_committed"
    )
    assert "UPDATE t SET x = 3" in line


async def a_session_that_closes_without_committing(eng):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    async with async_sessionmaker(eng)() as session:
        await session.execute(text("UPDATE t SET x = 4"))
        await asyncio.sleep(0.3)


async def test_a_hold_rolled_back_by_closing_the_session_names_the_session_owner(eng, caplog):
    """`watch_main_once`'s shape: a write autoflushed in a session closed without a commit, whose
    rollback is the pool's, on the connection's way back."""
    caplog.set_level(logging.WARNING, logger="hub.db.lock_holds")

    await a_session_that_closes_without_committing(eng)

    [line] = _slow_lines(caplog)
    assert "a_session_that_closes_without_committing" in line, line
