"""A writer's commit never runs the WAL checkpoint (`history-stays-bounded` FR-11, HSB-10).

On the operator's 2.7 GB database the checkpoint SQLite runs inside whichever commit takes the WAL
past 1000 pages made that one commit -- an agent's output line, a check run's results -- take
250-500 ms with nothing else writing. The Hub's connections turn the autocheckpoint off and
`sqlite_pragmas.Checkpointer` checkpoints on its own thread instead.

A checkpoint is what copies the WAL's pages into the main file, so the main file's size says
whether one ran: these build their own engine the way the Hub does (`engine.make_engine`).
"""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import text

from hub.db import engine as engine_module
from hub.db import sqlite_pragmas


def _url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


async def _write_past_the_threshold(eng) -> None:  # noqa: ANN001
    async with eng.begin() as conn:
        await conn.execute(text("CREATE TABLE IF NOT EXISTS blobs (b BLOB)"))
    # ~6 MB in one commit: more than 1000 pages of WAL, which is what SQLite's default
    # autocheckpoint would checkpoint inside this very commit.
    async with eng.begin() as conn:
        for _ in range(6):
            await conn.execute(text("INSERT INTO blobs VALUES (randomblob(1048576))"))


async def test_a_commit_past_the_threshold_leaves_the_checkpoint_to_the_checkpointer(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "hub.db"
    # The thread may not act while the commit's own behaviour is read.
    monkeypatch.setattr(sqlite_pragmas.checkpointer, "check", lambda path: False)
    eng = engine_module.make_engine(_url(path))
    try:
        async with eng.connect() as conn:
            assert (await conn.execute(text("PRAGMA wal_autocheckpoint"))).scalar() == 0
            await conn.rollback()
            await _write_past_the_threshold(eng)
        wal = os.path.getsize(str(path) + "-wal")
        assert wal > sqlite_pragmas.CHECKPOINT_AT_BYTES
        assert path.stat().st_size < 1024 * 1024, "the commit checkpointed its WAL itself"
        assert str(path.resolve()) in sqlite_pragmas.checkpointer.watching()

        # The real check, called here while the thread's stays inert, so the two cannot race.
        def check() -> bool:
            return sqlite_pragmas.Checkpointer.check(
                sqlite_pragmas.checkpointer, str(path.resolve())
            )

        assert check() is True
        assert path.stat().st_size > 5 * 1024 * 1024, "the checkpointer did not checkpoint"
        # Nothing written since: no checkpoint. The WAL file keeps its size, so its size alone
        # cannot say that; one small write since earns the next one.
        assert check() is False
        async with eng.begin() as conn:
            await conn.execute(text("INSERT INTO blobs VALUES (x'00')"))
        assert check() is True
    finally:
        await eng.dispose()


async def test_the_checkpointer_thread_checkpoints_on_its_own(tmp_path, monkeypatch) -> None:
    import asyncio

    monkeypatch.setattr(sqlite_pragmas, "CHECKPOINT_POLL_SECONDS", 0.05)
    path = tmp_path / "hub.db"
    eng = engine_module.make_engine(_url(path))
    try:
        await _write_past_the_threshold(eng)
        # A checkpoint is what moves the WAL's pages into the main file.
        for _ in range(200):
            if path.stat().st_size > 5 * 1024 * 1024:
                break
            await asyncio.sleep(0.05)
        assert path.stat().st_size > 5 * 1024 * 1024
    finally:
        await eng.dispose()


def test_a_removed_database_is_forgotten(tmp_path) -> None:
    path = tmp_path / "gone.db"
    sqlite_pragmas.checkpointer.watch(str(path))
    assert sqlite_pragmas.checkpointer.check(str(path)) is False
    assert str(path) not in sqlite_pragmas.checkpointer.watching()


async def test_an_in_memory_database_keeps_sqlites_autocheckpoint() -> None:
    eng = engine_module.make_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with eng.connect() as conn:
            assert (await conn.execute(text("PRAGMA wal_autocheckpoint"))).scalar() == 1000
    finally:
        await eng.dispose()
