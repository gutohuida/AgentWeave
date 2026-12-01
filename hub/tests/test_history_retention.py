"""History stays bounded: policies, defaults, settings and preview (`history-stays-bounded`).

policy-read-and-change (FR-1), defaults-new-and-existing (FR-2, with migration 0197 from 0193),
and the route side of preview-before-shorter (FR-14); then the pass (HSB-3): exact-boundary (FR-3),
flake-rates-unchanged (FR-4), citations-resolve (FR-5), readers-tolerate-removed (FR-15),
interrupted-pass-exactly-once and archive-conflict-stops (FR-6), archive-columns-and-drift (FR-7),
unwritable-archive-keeps-rows (FR-8) and paced batches (FR-11, in the small; the drive measures it
on the operator's copy).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import create_async_engine

from hub import (
    build_retrospective,
    check_history,
    history_archive,
    history_retention,
    run_divergence,
    trace_retention,
)
from hub.checkpoint_access import build_citations, recall_observation
from hub.checkpoints import compute_envelope, create_checkpoint
from hub.db.engine import async_session_factory, engine
from hub.db.models import (
    Agent,
    AgentOutput,
    CheckTestOutcome,
    Conversation,
    EventLog,
    HistoryPolicy,
    Project,
    Run,
    SpecDocument,
    Task,
    TraceSpan,
    UTCDateTime,
)
from tests.test_migrations import _create_all_at, _downgrade_to, _run, _upgrade_to

from .conftest import TEST_PROJECT_ID

PROJECT = TEST_PROJECT_ID
BASE = f"/api/v1/projects/{PROJECT}/history"
NOW = datetime.now(timezone.utc)

DEFAULT_READ = {
    "traces": (14, "archive"),
    "test_results": (14, "archive"),
    "agent_output": (90, "archive"),
    "event_log": (30, "delete"),
}


@pytest.fixture(autouse=True)
def _fresh_batch_sizes(monkeypatch) -> None:
    """Each test's pass starts at `BATCH_START`, not at a size an earlier test's pass reached."""
    monkeypatch.setattr(history_retention, "_batch_sizes", {})


def _policies(body: dict) -> dict:
    return {k["kind"]: (k["window_days"], k["action"]) for k in body["kinds"]}


# --- policy-read-and-change (FR-1) ---------------------------------------------------------------


async def test_policy_read_and_change(app, auth_headers) -> None:
    got = await app.get(f"{BASE}/settings", headers=auth_headers)
    assert got.status_code == 200, got.text
    assert _policies(got.json()) == DEFAULT_READ
    assert [k["kind"] for k in got.json()["kinds"]] == list(history_retention.KINDS)

    unconfirmed = await app.put(
        f"{BASE}/settings/test_results",
        json={"window_days": 5, "action": "delete"},
        headers=auth_headers,
    )
    assert unconfirmed.status_code == 409, unconfirmed.text
    assert unconfirmed.json()["detail"]["code"] == "removal_unconfirmed"
    assert _policies((await app.get(f"{BASE}/settings", headers=auth_headers)).json()) == (
        DEFAULT_READ
    )

    put = await app.put(
        f"{BASE}/settings/test_results",
        json={"window_days": 5, "action": "delete", "confirm_removal": True},
        headers=auth_headers,
    )
    assert put.status_code == 200, put.text
    changed = put.json()
    assert (changed["window_days"], changed["action"]) == (5, "delete")
    assert changed["window_days_chosen"] and changed["action_chosen"]
    assert changed["archive_state"] == "unused"

    read = _policies((await app.get(f"{BASE}/settings", headers=auth_headers)).json())
    assert read == {**DEFAULT_READ, "test_results": (5, "delete")}

    # The next pass reads the policy the route saved.
    async with async_session_factory() as db:
        assert await history_retention.windows(db, "test_results", [PROJECT]) == {
            PROJECT: (5, "delete")
        }


async def test_policy_window_out_of_range_is_refused_naming_the_range(app, auth_headers) -> None:
    for days in (0, 3651, -1):
        put = await app.put(
            f"{BASE}/settings/test_results",
            json={"window_days": days, "confirm_removal": True},
            headers=auth_headers,
        )
        assert put.status_code == 422, (days, put.text)
        detail = put.json()["detail"]
        assert detail["code"] == "window_out_of_range"
        assert "from 1 to 3650" in detail["message"]
        assert (detail["min"], detail["max"]) == (1, 3650)
        preview = await app.get(
            f"{BASE}/preview",
            params={"kind": "test_results", "window_days": days},
            headers=auth_headers,
        )
        assert preview.status_code == 422
        assert preview.json()["detail"]["code"] == "window_out_of_range"
    assert _policies((await app.get(f"{BASE}/settings", headers=auth_headers)).json()) == (
        DEFAULT_READ
    )


async def test_policy_unknown_kind_and_null_reset(app, auth_headers) -> None:
    unknown = await app.put(
        f"{BASE}/settings/messages", json={"window_days": 5}, headers=auth_headers
    )
    assert unknown.status_code == 422
    assert unknown.json()["detail"]["code"] == "unknown_kind"

    longer = await app.put(
        f"{BASE}/settings/event_log", json={"window_days": 60}, headers=auth_headers
    )
    assert longer.status_code == 200, longer.text  # a longer window removes nothing: no preview
    reset = await app.put(
        f"{BASE}/settings/event_log",
        json={"window_days": None, "confirm_removal": True},
        headers=auth_headers,
    )
    assert reset.status_code == 200
    assert (reset.json()["window_days"], reset.json()["window_days_chosen"]) == (30, False)
    action_only = await app.put(
        f"{BASE}/settings/event_log", json={"action": "archive"}, headers=auth_headers
    )
    assert action_only.status_code == 200
    assert (action_only.json()["window_days"], action_only.json()["action"]) == (30, "archive")


async def test_policy_traces_window_is_shared_with_trace_settings_and_the_next_pass(
    app, auth_headers
) -> None:
    """`/traces/settings` retention_days is the traces policy (D1), and the trace pass applies a
    window saved through `/history/settings` from its next run."""
    traces = f"/api/v1/projects/{PROJECT}/traces/settings"
    put = await app.put(traces, json={"retention_days": 140}, headers=auth_headers)
    assert put.status_code == 200, put.text
    read = _policies((await app.get(f"{BASE}/settings", headers=auth_headers)).json())
    assert read["traces"] == (140, "archive")

    put = await app.put(
        f"{BASE}/settings/traces",
        json={"window_days": 3, "action": "delete", "confirm_removal": True},
        headers=auth_headers,
    )
    assert put.status_code == 200, put.text
    got = (await app.get(traces, headers=auth_headers)).json()
    assert (got["retention_days"], got["retention_days_chosen"]) == (3, True)

    async with async_session_factory() as db:
        for name, age in (("old", 5), ("new", 2)):
            start = NOW - timedelta(days=age)
            db.add(
                TraceSpan(
                    span_id=uuid.uuid4().hex[:16],
                    trace_id=uuid.uuid4().hex,
                    project_id=PROJECT,
                    name=name,
                    operation="aw.request",
                    start_time=start,
                    trace_started_at=start,
                    attributes={},
                    events=[],
                )
            )
        await db.commit()
    await trace_retention.sweep()
    async with async_session_factory() as db:
        names = (
            await db.execute(
                text("SELECT name FROM trace_spans WHERE project_id = :p"), {"p": PROJECT}
            )
        ).scalars()
        assert set(names) == {"new"}


async def test_trace_settings_never_read_the_retired_column(app, auth_headers) -> None:
    """Nothing reads `trace_settings.retention_days` (D1): a value left in it changes nothing."""
    async with async_session_factory() as db:
        await db.execute(
            text(
                "INSERT INTO trace_settings (project_id, otlp_headers, export_enabled, "
                "exported_spans, record_reads, retention_days, updated_at) "
                "VALUES (:p, '{}', 0, 0, 0, 2, '2026-11-01 00:00:00')"
            ),
            {"p": PROJECT},
        )
        await db.commit()
    got = (
        await app.get(f"/api/v1/projects/{PROJECT}/traces/settings", headers=auth_headers)
    ).json()
    assert (got["retention_days"], got["retention_days_chosen"]) == (14, False)
    async with async_session_factory() as db:
        assert await history_retention.windows(db, "traces", [PROJECT]) == {
            PROJECT: (14, "archive")
        }


# --- defaults-new-and-existing (FR-2, migration 0197) --------------------------------------------


async def test_defaults_for_a_new_project(app) -> None:
    project_id = "proj-fresh-history"
    async with async_session_factory() as db:
        db.add(Project(id=project_id, name="fresh-history"))
        await db.commit()
    async with async_session_factory() as db:
        project = await db.get(Project, project_id)
        body = await history_retention.settings_body(db, project)
    assert _policies(body) == DEFAULT_READ
    for kind in body["kinds"]:
        assert not kind["window_days_chosen"] and not kind["action_chosen"]
        assert kind["rows"] is None and kind["measured_at"] is None  # no pass has measured yet
        assert kind["archive_state"] == ("unused" if kind["kind"] == "event_log" else "active")
    assert body["archive"]["path"].endswith(f"{project_id}.history.db")
    assert body["archive"]["folder_default"] is True
    assert body["archive"]["exists"] is False


def _schema(db_file) -> dict:
    with sqlite3.connect(db_file) as conn:
        return {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'index') "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }


def _seed_at(db_file, version: str) -> None:
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (version,))
        conn.execute("PRAGMA foreign_keys=OFF")
        for project_id in ("proj-new", "proj-chosen", "proj-unchosen"):
            conn.execute(
                "INSERT INTO projects (id, name, created_at) VALUES (?, ?, '2026-10-01 00:00:00')",
                (project_id, project_id),
            )
        for project_id, days in (("proj-chosen", 140), ("proj-unchosen", None), ("gone", 30)):
            conn.execute(
                "INSERT INTO trace_settings (project_id, otlp_headers, export_enabled, "
                "exported_spans, record_reads, retention_days, updated_at) "
                "VALUES (?, '{}', 0, 0, 0, ?, '2026-10-19 00:00:00')",
                (project_id, days),
            )
        conn.commit()


async def _read_policies(db_url: str, project_id: str) -> dict:
    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT kind, window_days, action FROM history_policies "
                        "WHERE project_id = :p"
                    ),
                    {"p": project_id},
                )
            ).fetchall()
    finally:
        await engine.dispose()
    stored = {
        kind: HistoryPolicy(project_id=project_id, kind=kind, window_days=days, action=action)
        for kind, days, action in rows
    }
    return {
        kind: (
            history_retention.window_days(stored.get(kind), kind),
            history_retention.action(stored.get(kind), kind),
        )
        for kind in history_retention.KINDS
    }


def test_defaults_migration_0197_from_0193_on_the_real_startup_path(tmp_path) -> None:
    """A real startup runs `create_all` (which builds `history_policies` empty) and then alembic:
    the chosen 140 days still carries over, as archive, and every other project reads defaults."""
    db_file = tmp_path / "startup.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    _seed_at(db_file, "0193")

    _upgrade_to(db_url, "0197")

    assert _run(_read_policies(db_url, "proj-new")) == DEFAULT_READ
    assert _run(_read_policies(db_url, "proj-unchosen")) == DEFAULT_READ
    assert _run(_read_policies(db_url, "proj-chosen")) == {
        **DEFAULT_READ,
        "traces": (140, "archive"),
    }
    with sqlite3.connect(db_file) as conn:
        assert conn.execute("SELECT count(*) FROM history_policies").fetchone() == (1,)
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0197",)


def test_defaults_migration_0197_upgrades_a_0196_schema_and_round_trips(tmp_path) -> None:
    db_file = tmp_path / "at0196.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("DROP INDEX ix_test_history_project_recorded")
        conn.execute("DROP TABLE history_policies")
        conn.execute("ALTER TABLE projects DROP COLUMN history_archive_folder")
        conn.execute("ALTER TABLE projects DROP COLUMN history_archive_previous")
        conn.commit()
    _seed_at(db_file, "0196")
    before = _schema(db_file)

    _upgrade_to(db_url, "0197")

    after = _schema(db_file)
    assert set(after) - set(before) == {"history_policies", "ix_test_history_project_recorded"}
    assert [name for name in before if before[name] != after[name]] == ["projects"]
    with sqlite3.connect(db_file) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
        assert {"history_archive_folder", "history_archive_previous"} <= columns
        index = conn.execute("PRAGMA index_info(ix_test_history_project_recorded)").fetchall()
        assert [row[2] for row in index] == ["project_id", "recorded_at"]
        # The retired column is left in place, unread.
        assert conn.execute(
            "SELECT retention_days FROM trace_settings WHERE project_id = 'proj-chosen'"
        ).fetchone() == (140,)
    assert _run(_read_policies(db_url, "proj-chosen"))["traces"] == (140, "archive")
    assert _run(_read_policies(db_url, "proj-new")) == DEFAULT_READ

    _downgrade_to(db_url, "0196")

    assert _schema(db_file) == before


# --- preview-before-shorter, the route side (FR-14) ----------------------------------------------


async def _outputs(ages_days, kind: str = "tool_result") -> None:
    async with async_session_factory() as db:
        for age in ages_days:
            db.add(
                AgentOutput(
                    id=uuid.uuid4().hex,
                    project_id=PROJECT,
                    agent="dev",
                    content="x" * 1000,
                    kind=kind,
                    timestamp=NOW - timedelta(days=age),
                )
            )
        await db.commit()


async def test_preview_before_shorter(app, auth_headers) -> None:
    put = await app.put(
        f"{BASE}/settings/agent_output",
        json={"window_days": 30, "confirm_removal": True},
        headers=auth_headers,
    )
    assert put.status_code == 200, put.text
    # Rows aged 10-30 days: 13 older than 5 days and outside text, 2 text lines that never leave,
    # 1 row inside 5 days.
    await _outputs([10 + i for i in range(13)])
    await _outputs([12, 20], kind="text")
    await _outputs([1])

    preview = await app.get(
        f"{BASE}/preview", params={"kind": "agent_output", "window_days": 5}, headers=auth_headers
    )
    assert preview.status_code == 200, preview.text
    shown = preview.json()
    assert (shown["kind"], shown["window_days"], shown["rows"], shown["action"]) == (
        "agent_output",
        5,
        13,
        "archive",
    )
    assert 0 < shown["approx_mb"] < 1

    # Not confirmed: the 409 carries the same preview, and 30 days stays (cancelling saves nothing).
    refused = await app.put(
        f"{BASE}/settings/agent_output", json={"window_days": 5}, headers=auth_headers
    )
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "removal_unconfirmed"
    assert detail["preview"] == shown
    read = _policies((await app.get(f"{BASE}/settings", headers=auth_headers)).json())
    assert read["agent_output"] == (30, "archive")

    confirmed = await app.put(
        f"{BASE}/settings/agent_output",
        json={"window_days": 5, "confirm_removal": True},
        headers=auth_headers,
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["window_days"] == 5

    # The previewed count is exactly the set of rows the pass selects for removal.
    async with async_session_factory() as db:
        params = {"project_id": PROJECT, "cutoff": history_retention.cutoff(5)}
        removed = (
            await db.execute(
                history_retention._bound(history_retention.candidates_sql("agent_output")),
                params,
            )
        ).scalars()
        assert len(list(removed)) == shown["rows"]


async def test_preview_names_delete_when_the_change_sets_it(app, auth_headers) -> None:
    await _outputs([40])
    preview = await app.get(
        f"{BASE}/preview",
        params={"kind": "agent_output", "window_days": 30, "action": "delete"},
        headers=auth_headers,
    )
    assert (preview.json()["rows"], preview.json()["action"]) == (1, "delete")
    refused = await app.put(
        f"{BASE}/settings/agent_output",
        json={"window_days": 30, "action": "delete"},
        headers=auth_headers,
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["preview"]["action"] == "delete"
    assert _policies((await app.get(f"{BASE}/settings", headers=auth_headers)).json())[
        "agent_output"
    ] == (90, "archive")


async def test_preview_test_results_keeps_each_running_tests_newest_100(app, auth_headers) -> None:
    """The preview counts with the pass's floor (FR-4): a still-running test keeps its newest 100
    results by id within its check; a test with nothing inside the window keeps none."""
    async with async_session_factory() as db:
        rows = []
        old = NOW - timedelta(days=20)
        for i in range(150):  # still running: one recent result below
            rows.append(("check", "t::running", old + timedelta(seconds=i)))
        rows.append(("check", "t::running", NOW - timedelta(hours=1)))
        for i in range(120):  # the same test under another check, with nothing recent
            rows.append(("other", "t::running", old + timedelta(seconds=i)))
        for i in range(130):  # renamed: nothing inside the window, no floor
            rows.append(("check", "t::renamed", old + timedelta(seconds=i)))
        db.add_all(
            CheckTestOutcome(
                project_id=PROJECT,
                check_name=check,
                test_id=test_id,
                outcome="passed",
                check_run_id="run",
                phase="review",
                recorded_at=at,
            )
            for check, test_id, at in rows
        )
        await db.commit()
    preview = await app.get(
        f"{BASE}/preview", params={"kind": "test_results", "window_days": 5}, headers=auth_headers
    )
    assert preview.status_code == 200, preview.text
    # running/check: 151 results, newest 100 kept -> 51 old ones leave. other/t::running and
    # t::renamed have nothing inside the window: all 120 + 130 leave.
    assert preview.json()["rows"] == 51 + 120 + 130


# --- The pass (HSB-3): what leaves, what stays, and the archive -----------------------------------

PASS_NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
OWNER = "claude-1"


@pytest.fixture
async def archive_folder(app, tmp_path):
    """The test project's archive in its own folder, not beside the suite's shared database."""
    folder = tmp_path / "archive"
    folder.mkdir()
    await _archive_into(folder)
    return folder


async def _archive_into(folder) -> None:
    async with async_session_factory() as db:
        (await db.get(Project, PROJECT)).history_archive_folder = str(folder)
        await db.commit()


async def _policy(kind: str, days: int, action: str | None = None) -> None:
    async with async_session_factory() as db:
        row = await history_retention.policy_row(db, PROJECT, kind)
        row.window_days = days
        if action is not None:
            row.action = action
        await db.commit()


def _span_row(span_id: str, start: datetime, name: str = "s") -> TraceSpan:
    return TraceSpan(
        span_id=span_id,
        trace_id=uuid.uuid4().hex,
        project_id=PROJECT,
        name=name,
        operation="aw.request",
        start_time=start,
        trace_started_at=start,
        attributes={"pad": "x" * 50},
        events=[],
    )


def _result(check: str, test_id: str, at: datetime, outcome: str = "passed", id_=None):
    return CheckTestOutcome(
        id=id_,
        project_id=PROJECT,
        check_name=check,
        test_id=test_id,
        outcome=outcome,
        check_run_id="run",
        phase="review",
        recorded_at=at,
    )


def _output(id_: str, at: datetime, kind: str = "tool_result", **columns) -> AgentOutput:
    return AgentOutput(
        id=id_,
        project_id=PROJECT,
        agent=columns.pop("agent", OWNER),
        content=columns.pop("content", f"content of {id_}"),
        kind=kind,
        timestamp=at,
        **columns,
    )


def _event(id_: str, at: datetime) -> EventLog:
    return EventLog(
        id=id_, project_id=PROJECT, event_type="context_warning", agent="a", data={}, timestamp=at
    )


async def _seed(*rows) -> None:
    async with async_session_factory() as db:
        db.add_all(rows)
        await db.commit()


async def _live(table: str, key: str) -> set:
    async with async_session_factory() as db:
        rows = await db.execute(
            text(f"SELECT {key} FROM {table} WHERE project_id = :p"), {"p": PROJECT}
        )
        return set(rows.scalars())


async def _live_rows(table: str, key: str) -> dict:
    async with async_session_factory() as db:
        rows = (
            await db.execute(text(f"SELECT * FROM {table} WHERE project_id = :p"), {"p": PROJECT})
        ).mappings()
        return {row[key]: dict(row) for row in rows}


async def _live_file() -> str:
    """The file the suite's engine has open (the engine's URL is not always its path)."""
    async with engine.connect() as conn:
        rows = (await conn.exec_driver_sql("PRAGMA database_list")).fetchall()
    path = next(row[2] for row in rows if row[1] == "main")
    assert path and os.path.exists(path), rows
    return path


def _archive(folder) -> sqlite3.Connection:
    connection = sqlite3.connect(str(folder / f"{PROJECT}.history.db"))
    connection.row_factory = sqlite3.Row
    return connection


def _archived(folder, table: str, key: str) -> dict:
    connection = _archive(folder)
    try:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        if not exists:
            return {}
        return {row[key]: dict(row) for row in connection.execute(f"SELECT * FROM {table}")}
    finally:
        connection.close()


async def _settings(app, auth_headers) -> dict:
    got = await app.get(f"{BASE}/settings", headers=auth_headers)
    assert got.status_code == 200, got.text
    return {kind["kind"]: kind for kind in got.json()["kinds"]}


# exact-boundary (FR-3)


async def test_boundary_rows_a_minute_either_side_of_every_kinds_edge(
    app, auth_headers, archive_folder
) -> None:
    days = 3
    for kind in history_retention.KINDS:
        await _policy(kind, days)
    edge = PASS_NOW - timedelta(days=days)
    outside, inside = edge - timedelta(minutes=1), edge + timedelta(minutes=1)
    await _seed(
        _span_row("span-outside", outside),
        _span_row("span-inside", inside),
        # Different tests, so the outside one has no floor: nothing of it is inside the window.
        _result("check", "t::outside", outside, id_=1),
        _result("check", "t::inside", inside, id_=2),
        _output("out-outside", outside),
        _output("out-inside", inside),
        _event("evt-outside", outside),
        _event("evt-inside", inside),
    )
    await history_retention.sweep(now=PASS_NOW)

    assert await _live("trace_spans", "span_id") == {"span-inside"}
    assert await _live("test_history", "id") == {2}
    assert await _live("agent_outputs", "id") == {"out-inside"}
    assert await _live("event_logs", "id") == {"evt-inside"}
    # Archived per the action (traces, test results and agent output archive by default; the
    # event log deletes, so none of it reaches the archive).
    assert set(_archived(archive_folder, "trace_spans", "span_id")) == {"span-outside"}
    assert set(_archived(archive_folder, "test_history", "id")) == {1}
    assert set(_archived(archive_folder, "agent_outputs", "id")) == {"out-outside"}
    assert _archived(archive_folder, "event_logs", "id") == {}

    # The figures the settings show are the pass's (FR-12).
    shown = await _settings(app, auth_headers)
    for kind in history_retention.KINDS:
        assert shown[kind]["rows"] == 1, kind
        assert shown[kind]["approx_mb"] is not None and shown[kind]["approx_mb"] >= 0
        assert datetime.fromisoformat(shown[kind]["oldest_at"]) == inside
        assert datetime.fromisoformat(shown[kind]["measured_at"]) == PASS_NOW
    assert shown["traces"]["archive_state"] == "active"
    assert shown["event_log"]["archive_state"] == "unused"


# flake-rates-unchanged (FR-4)


def _rates(rows: list) -> dict:
    return {
        (r["check_name"], r["test_id"]): (r["flake_rate"], r["window_runs"], r["window_flips"])
        for r in rows
    }


async def test_floor_keeps_each_running_tests_newest_100_and_its_flake_rate(
    app, archive_folder
) -> None:
    await _policy("test_results", 1)
    old = PASS_NOW - timedelta(days=3)
    recent = PASS_NOW - timedelta(hours=1)
    # Renamed: nothing inside the window, so no floor.
    rows = [_result("check", "t::renamed", old + timedelta(seconds=i)) for i in range(130)]
    # Still running, with flips; recorded times run backwards as ids rise, so id order and time
    # order disagree.
    for i in range(150):
        outcome = "flipped" if i % 7 == 0 else "passed"
        rows.append(_result("check", "t::a", old - timedelta(minutes=i), outcome))
    rows.append(_result("check", "t::a", recent))
    # The same test under a second check: its own floor.
    for i in range(120):
        outcome = "flipped" if i % 5 == 0 else "passed"
        rows.append(_result("other", "t::a", old + timedelta(minutes=i), outcome))
    rows.append(_result("other", "t::a", recent, "flipped"))
    await _seed(*rows)

    async with async_session_factory() as db:
        before = _rates(await check_history.flake_rates(db, PROJECT))
        newest = {}
        for check in ("check", "other"):
            ids = (
                await db.execute(
                    text(
                        "SELECT id FROM test_history WHERE project_id = :p AND check_name = :c "
                        "AND test_id = 't::a' ORDER BY id DESC LIMIT 100"
                    ),
                    {"p": PROJECT, "c": check},
                )
            ).scalars()
            newest[check] = set(ids)

    await history_retention.sweep(now=PASS_NOW)

    async with async_session_factory() as db:
        for check in ("check", "other"):
            kept = (
                await db.execute(
                    text(
                        "SELECT id FROM test_history WHERE project_id = :p AND check_name = :c "
                        "AND test_id = 't::a'"
                    ),
                    {"p": PROJECT, "c": check},
                )
            ).scalars()
            assert set(kept) == newest[check], check
        renamed = (
            await db.execute(text("SELECT count(*) FROM test_history WHERE test_id = 't::renamed'"))
        ).scalar()
        assert renamed == 0
        after = _rates(await check_history.flake_rates(db, PROJECT))
    for group in (("check", "t::a"), ("other", "t::a")):
        assert after[group] == before[group], group
        assert before[group][0] is not None


# citations-resolve (FR-5)


async def test_citations_resolve_after_tool_and_thinking_lines_leave(app, archive_folder) -> None:
    await _policy("agent_output", 1)
    old = PASS_NOW - timedelta(days=2)
    async with async_session_factory() as db:
        db.add(Agent(id=f"agent-{OWNER}", project_id=PROJECT, name=OWNER))
        conversation = Conversation(
            id="conv-cited", project_id=PROJECT, agent=OWNER, lifecycle="open"
        )
        db.add(conversation)
        db.add(Run(id="run-cited", project_id=PROJECT, agent=OWNER, conversation_id="conv-cited"))
        for i, kind in enumerate(
            ["text", "tool_use", "tool_result", "text", "thinking", "tool_result", "text"]
        ):
            db.add(
                _output(
                    f"out-cited-{i}",
                    old + timedelta(seconds=i),
                    kind,
                    conversation_id="conv-cited",
                    run_id="run-cited",
                    sequence=i,
                    content=f"{kind} line {i} " + "y" * 300,
                )
            )
        await db.commit()
        checkpoint = await create_checkpoint(
            db,
            conversation,
            trigger="operator",
            envelope=await compute_envelope(db, conversation),
            body="## Objective\n\ncited",
        )
        checkpoint.citations = await build_citations(db, "conv-cited", ["run-cited"])
        await db.commit()
        cited = [entry["id"] for entry in checkpoint.citations]
        before = {
            output_id: (await recall_observation(db, OWNER, PROJECT, output_id))["content"]
            for output_id in cited
        }
    assert sorted(cited) == ["out-cited-0", "out-cited-3", "out-cited-6"]

    await history_retention.sweep(now=PASS_NOW)

    live = await _live_rows("agent_outputs", "id")
    assert {row["kind"] for row in live.values()} == {"text"}
    assert set(live) == set(cited)
    async with async_session_factory() as db:
        for output_id in cited:
            recalled = await recall_observation(db, OWNER, PROJECT, output_id)
            assert recalled["content"] == before[output_id]


# readers-tolerate-removed (FR-15)


async def test_readers_tolerate_removed_output(app, archive_folder) -> None:
    await _policy("agent_output", 1)
    old = PASS_NOW - timedelta(days=2)
    document_id = "spdoc-hsb3-retro"
    await _seed(
        SpecDocument(
            id=document_id,
            project_id=PROJECT,
            path="spec/changes/hsb3-retro/spec.json",
            title="Retro over removed output",
            kind="change-spec",
            phase="approved",
        ),
    )
    await _seed(
        Task(
            id="task-hsb3-retro",
            project_id=PROJECT,
            title="A task",
            status="under_review",
            spec_document_id=document_id,
            spec_task_key="a-task",
        )
    )
    await _seed(
        # `failed` flags the run, so the retrospective reads its transcript.
        Run(
            id="run-hsb3-retro",
            project_id=PROJECT,
            agent=OWNER,
            task_id="task-hsb3-retro",
            status="failed",
            started_at=old,
            ended_at=old + timedelta(minutes=5),
        ),
        _output("out-r-text", old, "text", run_id="run-hsb3-retro", sequence=1, content="hello"),
        _output("out-r-tool", old, "tool_use", run_id="run-hsb3-retro", sequence=2),
        _output(
            "out-r-diag",
            old,
            "diagnostic",
            run_id="run-hsb3-retro",
            sequence=3,
            payload={
                "code": run_divergence.REFUSAL_END_CODES[0],
                "facts": {"label": "Bash", "reason": "refused"},
            },
        ),
    )
    async with async_session_factory() as db:
        assert await run_divergence.refusal_that_ended_the_turn(db, "run-hsb3-retro") == {
            "label": "Bash",
            "reason": "refused",
        }

    await history_retention.sweep(now=PASS_NOW)
    assert await _live("agent_outputs", "id") == {"out-r-text"}

    async with async_session_factory() as db:
        record = await build_retrospective.assemble(db, await db.get(SpecDocument, document_id))
        assert record.transcripts["run-hsb3-retro"] == "[text] hello"
        assert await run_divergence.refusal_that_ended_the_turn(db, "run-hsb3-retro") is None


# interrupted-pass-exactly-once (FR-6)


async def test_interrupted_pass_between_archive_and_delete_completes_exactly_once(
    app, archive_folder, monkeypatch
) -> None:
    await _policy("agent_output", 1)
    old = PASS_NOW - timedelta(days=2)
    await _seed(*(_output(f"out-int-{i:02d}", old + timedelta(seconds=i)) for i in range(30)))
    before = await _live_rows("agent_outputs", "id")

    async def crash(kind, matched):  # noqa: ANN001
        raise RuntimeError("the Hub stopped between the archive commit and the live delete")

    monkeypatch.setattr(history_retention, "_after_archive_commit", crash)
    await history_retention.sweep(now=PASS_NOW)
    # The batch is in both: archived and committed, and still live.
    assert set(_archived(archive_folder, "agent_outputs", "id")) == set(before)
    assert await _live("agent_outputs", "id") == set(before)

    monkeypatch.setattr(history_retention, "_after_archive_commit", None)
    await history_retention.sweep(now=PASS_NOW)
    assert await _live("agent_outputs", "id") == set()
    connection = _archive(archive_folder)
    try:
        assert connection.execute("SELECT count(*) FROM agent_outputs").fetchone()[0] == 30
    finally:
        connection.close()
    archived = _archived(archive_folder, "agent_outputs", "id")
    assert archived == before  # once each, with its live content; none missing from both


# archive-conflict-stops (FR-6, D7)


async def test_archive_conflict_stops_the_kind_and_removes_nothing_of_it(
    app, auth_headers, archive_folder, monkeypatch
) -> None:
    await _policy("test_results", 1)
    await _policy("traces", 1)
    old = PASS_NOW - timedelta(days=2)
    await _seed(
        *(_result("check", "t::gone", old + timedelta(seconds=i), id_=i) for i in (1, 2, 3))
    )
    await _seed(_span_row("span-updated", old, name="as first read"))

    # An archive already holding id 2 with other content (a reused rowid).
    async with engine.connect() as conn:
        columns = await history_retention._live_columns(conn, "test_history")
    archive = history_archive.Archive.open(archive_folder, PROJECT, create_folder=False)
    try:
        archive.bring_into_step("test_history", columns, None)
        archive.connection.execute(
            "INSERT INTO test_history (id, project_id, check_name, test_id, file, outcome, "
            "check_run_id, phase, commit_sha, recorded_at) VALUES (2, ?, 'check', 't::earlier', "
            "'', 'failed', 'run-earlier', 'review', NULL, '2026-01-01 00:00:00.000000')",
            (PROJECT,),
        )
    finally:
        archive.close()
    earlier = _archived(archive_folder, "test_history", "id")[2]

    async def update_span(kind, keys):  # noqa: ANN001
        # The span changes after its key was read as a candidate and before its batch runs.
        if kind == "traces":
            async with async_session_factory() as db:
                await db.execute(
                    text("UPDATE trace_spans SET name = 'updated', ended = 1 WHERE span_id = :s"),
                    {"s": "span-updated"},
                )
                await db.commit()

    monkeypatch.setattr(history_retention, "_before_batch", update_span)
    await history_retention.sweep(now=PASS_NOW)

    assert await _live("test_history", "id") == {1, 2, 3}  # nothing of the kind removed
    assert _archived(archive_folder, "test_history", "id")[2] == earlier  # unchanged
    shown = await _settings(app, auth_headers)
    assert shown["test_results"]["archive_state"] == "stopped"
    assert shown["test_results"]["archive_stopped_reason"].startswith("archive_conflict: ")
    # The updated span is archived with its updated content.
    assert await _live("trace_spans", "span_id") == set()
    span = _archived(archive_folder, "trace_spans", "span_id")["span-updated"]
    assert (span["name"], span["ended"]) == ("updated", 1)
    assert shown["traces"]["archive_state"] == "active"

    # The conflict stays until resolved: the next pass removes nothing either.
    monkeypatch.setattr(history_retention, "_before_batch", None)
    await history_retention.sweep(now=PASS_NOW)
    assert await _live("test_history", "id") == {1, 2, 3}
    shown = await _settings(app, auth_headers)
    assert shown["test_results"]["archive_state"] == "stopped"


# archive-columns-and-drift (FR-7)


async def test_archive_shape_follows_a_live_column_added_by_a_migration(
    app, archive_folder
) -> None:
    for kind in history_retention.KINDS:
        await _policy(kind, 1, "archive")
    old = PASS_NOW - timedelta(days=2)
    await _seed(
        _span_row("span-shape", old),
        _result("check", "t::shape", old, id_=7),
        _output("out-shape", old),
        _event("evt-shape", old),
        # The project's newest result is never removed by a pass (`_TestPager`: a rowid is reused
        # only when the highest is freed); a recent one is.
        _result("check", "t::recent", PASS_NOW, id_=8),
    )
    await history_retention.sweep(now=PASS_NOW)
    tables = {
        "trace_spans": "span_id",
        "test_history": "id",
        "agent_outputs": "id",
        "event_logs": "id",
    }
    first = {table: _archived(archive_folder, table, key) for table, key in tables.items()}
    assert all(len(rows) == 1 for rows in first.values()), first

    async with engine.connect() as conn:
        await conn.exec_driver_sql("ALTER TABLE agent_outputs ADD COLUMN extra_note TEXT")
        await conn.commit()
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    "INSERT INTO agent_outputs (id, project_id, agent, content, kind, timestamp, "
                    "extra_note) VALUES ('out-shape-2', :p, 'a', 'c', 'tool_use', :at, 'noted')"
                ).bindparams(bindparam("at", type_=UTCDateTime())),
                {"p": PROJECT, "at": old},
            )
            await conn.commit()
        await history_retention.sweep(now=PASS_NOW)

        connection = _archive(archive_folder)
        async with engine.connect() as conn:
            revision = await history_retention._revision(conn)
            for table in tables:
                live = [c[0] for c in await history_retention._live_columns(conn, table)]
                archived = [r[1] for r in connection.execute(f"PRAGMA table_info({table})")]
                assert archived == live, table
                recorded = connection.execute(
                    "SELECT columns, alembic_revision FROM archive_schema WHERE table_name = ?",
                    (table,),
                ).fetchone()
                assert json.loads(recorded[0]) == live, table
                assert recorded[1] == revision, table
        connection.close()
        archived = _archived(archive_folder, "agent_outputs", "id")
        assert archived["out-shape-2"]["extra_note"] == "noted"
        # The row archived before the column existed is unchanged.
        assert {k: v for k, v in archived["out-shape"].items() if k != "extra_note"} == (
            first["agent_outputs"]["out-shape"]
        )
        assert archived["out-shape"]["extra_note"] is None
        for table, key in tables.items():
            if table != "agent_outputs":
                assert _archived(archive_folder, table, key) == first[table]
        assert await _live("agent_outputs", "id") == set()
    finally:
        async with engine.connect() as conn:
            await conn.exec_driver_sql("ALTER TABLE agent_outputs DROP COLUMN extra_note")
            await conn.commit()


async def test_archive_shape_out_of_step_stops_the_kind_naming_the_column(
    app, auth_headers, archive_folder
) -> None:
    await _policy("agent_output", 1)
    old = PASS_NOW - timedelta(days=2)
    await _seed(_output("out-drift", old))
    # The archive has a column the live table no longer has (a migration dropped it).
    async with engine.connect() as conn:
        columns = await history_retention._live_columns(conn, "agent_outputs")
    archive = history_archive.Archive.open(archive_folder, PROJECT, create_folder=False)
    try:
        archive.bring_into_step("agent_outputs", columns + [("dropped_col", "TEXT", 0)], None)
    finally:
        archive.close()

    await history_retention.sweep(now=PASS_NOW)
    assert await _live("agent_outputs", "id") == {"out-drift"}
    shown = (await _settings(app, auth_headers))["agent_output"]
    assert shown["archive_state"] == "stopped"
    assert shown["archive_stopped_reason"].startswith(
        "schema_out_of_step: agent_outputs.dropped_col"
    )
    assert _archived(archive_folder, "agent_outputs", "id") == {}


# unwritable-archive-keeps-rows (FR-8)


async def test_unwritable_archive_folder_keeps_rows_then_resumes(
    app, auth_headers, tmp_path
) -> None:
    folder = tmp_path / "blocked"
    folder.write_text("a file where the folder should be: nothing can be created in it")
    await _archive_into(folder)
    await _policy("agent_output", 1)
    old = PASS_NOW - timedelta(days=2)
    await _seed(*(_output(f"out-blocked-{i}", old) for i in range(5)))

    await history_retention.sweep(now=PASS_NOW)
    assert len(await _live("agent_outputs", "id")) == 5
    shown = (await _settings(app, auth_headers))["agent_output"]
    assert shown["archive_state"] == "stopped"
    assert shown["archive_stopped_reason"].startswith("not_writable: ")

    folder.unlink()
    folder.mkdir()
    await history_retention.sweep(now=PASS_NOW)
    assert await _live("agent_outputs", "id") == set()
    assert len(_archived(folder, "agent_outputs", "id")) == 5
    shown = (await _settings(app, auth_headers))["agent_output"]
    assert (shown["archive_state"], shown["archive_stopped_reason"]) == ("active", None)


async def test_unwritable_archive_file_keeps_rows_then_resumes(
    app, auth_headers, archive_folder
) -> None:
    await _policy("agent_output", 1)
    old = PASS_NOW - timedelta(days=2)
    await _seed(_output("out-ro-0", old))
    await history_retention.sweep(now=PASS_NOW)  # the archive now exists
    path = archive_folder / f"{PROJECT}.history.db"
    await _seed(*(_output(f"out-ro-{i}", old) for i in range(1, 4)))
    os.chmod(path, stat.S_IREAD)
    try:
        await history_retention.sweep(now=PASS_NOW)
        assert len(await _live("agent_outputs", "id")) == 3
        shown = (await _settings(app, auth_headers))["agent_output"]
        assert shown["archive_state"] == "stopped"
        assert shown["archive_stopped_reason"].split(":")[0] in ("not_writable", "archive_error")
    finally:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    await history_retention.sweep(now=PASS_NOW)
    assert await _live("agent_outputs", "id") == set()
    assert len(_archived(archive_folder, "agent_outputs", "id")) == 4
    shown = (await _settings(app, auth_headers))["agent_output"]
    assert (shown["archive_state"], shown["archive_stopped_reason"]) == ("active", None)


async def test_paced_batches_hold_the_write_lock_briefly_and_writers_get_in(
    app, archive_folder, monkeypatch
) -> None:
    """paced-removal (FR-11), in the small: a backlog leaves in many batches, each holding the
    write lock within the budget on this disk, and a writer between them is never refused."""
    await _policy("agent_output", 1)
    old = PASS_NOW - timedelta(days=2)
    async with engine.connect() as conn:
        await conn.execute(
            AgentOutput.__table__.insert(),
            [
                {
                    "id": f"out-backlog-{i:05d}",
                    "project_id": PROJECT,
                    "agent": OWNER,
                    "content": "z" * 400,
                    "kind": "tool_result",
                    "timestamp": old,
                }
                for i in range(6000)
            ],
        )
        await conn.commit()
    sweeping = asyncio.create_task(history_retention.sweep(now=PASS_NOW))
    waits = []
    while not sweeping.done():
        started = time.perf_counter()
        await _seed(_output(f"out-new-{len(waits)}", PASS_NOW))
        waits.append(time.perf_counter() - started)
        await asyncio.sleep(0.02)
    report = (await sweeping)[PROJECT]["agent_output"]
    assert report["removed"] == 6000
    assert report["batches"] >= 3
    assert report["longest_hold_ms"] < 1000  # generous for a busy CI disk; the drive measures
    assert waits and max(waits) < 5


async def test_test_result_batches_are_the_size_the_pacing_asks_for(
    app, archive_folder, monkeypatch
) -> None:
    """paced-removal (FR-11), HSB-9: a batch of test results is no larger than the pacing asked
    for. The pager read 2000 results a page and returned every leaver of it, so each batch was
    about 2000 rows and held the write lock 0.8-5 s on the operator's copy, whatever the halving
    asked. Every old result still leaves, and each running test keeps its newest 100."""
    await _policy("test_results", 1)
    old = PASS_NOW - timedelta(days=2)
    rows = [
        {
            "project_id": PROJECT,
            "check_name": "pace",
            "test_id": f"t::gone_{i % 7}",
            "outcome": "passed",
            "check_run_id": "run",
            "phase": "review",
            "recorded_at": old,
        }
        for i in range(3000)
    ]
    rows += [{**row, "test_id": "t::running"} for row in rows[:150]]
    rows.append({**rows[0], "test_id": "t::running", "recorded_at": PASS_NOW})
    async with engine.connect() as conn:
        await conn.execute(CheckTestOutcome.__table__.insert(), rows)
        await conn.commit()
    sizes: list = []

    async def record(kind: str, keys: list) -> None:
        sizes.append(len(keys))

    monkeypatch.setattr(history_retention, "_before_batch", record)
    report = (await history_retention.sweep(now=PASS_NOW, kinds=("test_results",)))[PROJECT]
    assert sizes[0] <= history_retention.BATCH_START, sizes
    assert all(b <= 2 * a for a, b in zip(sizes, sizes[1:], strict=False)), sizes
    # 3000 old results of tests with nothing recent, and the 51 of the running test's 151 below
    # its newest 100.
    assert report["test_results"]["removed"] == 3051 == sum(sizes)
    async with async_session_factory() as db:
        left = (
            await db.execute(
                text(
                    "SELECT test_id, count(*) FROM test_history WHERE check_name = 'pace' "
                    "GROUP BY test_id"
                )
            )
        ).all()
    assert dict(left) == {"t::running": 100}


def test_the_next_batch_is_sized_to_the_lock_target() -> None:
    """paced-removal (FR-11): a batch that held the lock 4x the target is followed by one a
    quarter its size, a fast one by at most twice its size, both within the bounds."""
    target = history_retention.LOCK_TARGET_SECONDS
    assert history_retention.next_batch(400, 4 * target) == 100
    assert history_retention.next_batch(100, target / 100) == 200
    assert history_retention.next_batch(100, 0) == 200
    assert history_retention.next_batch(20, 10.0) == history_retention.BATCH_MIN
    assert history_retention.next_batch(1500, 0) == history_retention.BATCH_MAX


def test_a_batch_whose_checkpoints_were_slow_is_followed_by_a_smaller_one() -> None:
    """paced-removal (FR-11), HSB-9: a batch's checkpoints, after the lock is let go, are disk work
    every other writer's commit waits behind, so a slow one shrinks the next batch as a long hold
    does, and the pass then sleeps at least as long as the batch cost."""
    target = history_retention.CHECKPOINT_TARGET_SECONDS
    assert history_retention.next_batch(400, 0.001, 4 * target) == 100
    assert history_retention.next_batch(100, 0.001, 0) == 200
    assert history_retention.pause_after(2.0) >= 2.0
    assert history_retention.pause_after(0.0) == history_retention.PAUSE_SECONDS


def test_an_archive_commit_never_checkpoints_the_archive(tmp_path) -> None:
    """paced-removal (FR-11), HSB-9: the archive's commit runs inside the live write lock (D5), so
    it must not checkpoint. With SQLite's default, the commit that took the archive's WAL past
    1000 pages copied and synced the archive file inside the live hold: holds of 400 ms to 1.3 s
    on the operator's copy. Its frames reach the file only by `checkpoint`, outside the lock."""
    archive = history_archive.Archive.open(tmp_path, PROJECT, create_folder=True)
    try:
        archive.bring_into_step(
            "agent_outputs", [("id", "VARCHAR", 1), ("content", "TEXT", 0)], None
        )
        path = tmp_path / f"{PROJECT}.history.db"
        empty = path.stat().st_size
        for batch in range(8):  # ~8 MB of rows, past 1000 pages of WAL twice over
            rows = [(f"out-{batch}-{i}", "x" * 4000) for i in range(250)]
            matched, differ = archive.write_and_verify(
                "agent_outputs", "id", ["id", "content"], rows
            )
            assert len(matched) == 250 and not differ
        assert path.stat().st_size == empty
        archive.checkpoint()
        assert path.stat().st_size > 4 * 1024 * 1024
    finally:
        archive.close()


async def test_the_pass_checkpoints_the_archive_with_the_write_lock_let_go(
    app, archive_folder, monkeypatch
) -> None:
    """paced-removal (FR-11), HSB-9: the archive's checkpoint runs after the batch's live commit,
    so another writer can take the write lock while it runs."""
    await _policy("agent_output", 1)
    await _seed(*[_output(f"out-ckpt-{i}", PASS_NOW - timedelta(days=2)) for i in range(30)])
    live = await _live_file()
    free: list = []
    checkpoint = history_archive.Archive.checkpoint

    def probing(self) -> None:
        connection = sqlite3.connect(live, timeout=0, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("ROLLBACK")
            free.append(True)
        except sqlite3.OperationalError:
            free.append(False)
        finally:
            connection.close()
        checkpoint(self)

    monkeypatch.setattr(history_archive.Archive, "checkpoint", probing)
    report = (await history_retention.sweep(now=PASS_NOW, kinds=("agent_output",)))[PROJECT]
    assert report["agent_output"]["removed"] == 30
    assert free and all(free), free


async def test_inside_the_write_lock_the_archive_writes_nothing(
    app, archive_folder, monkeypatch
) -> None:
    """paced-removal (FR-11), HSB-9: a batch's durable archive write comes before the live write
    lock is taken, so inside it the archive only compares. Its commit's sync, inside the lock,
    took up to 0.75 s on the operator's copy, and every other writer waited it out."""
    await _policy("agent_output", 1)
    await _seed(*[_output(f"out-pre-{i}", PASS_NOW - timedelta(days=2)) for i in range(30)])
    written: list = []
    verify = history_archive.Archive.write_and_verify

    def counting(self, *args, **kwargs):
        before = self.connection.total_changes
        result = verify(self, *args, **kwargs)
        written.append(self.connection.total_changes - before)
        return result

    monkeypatch.setattr(history_archive.Archive, "write_and_verify", counting)
    report = (await history_retention.sweep(now=PASS_NOW, kinds=("agent_output",)))[PROJECT]
    assert report["agent_output"]["removed"] == 30
    assert len(_archived(archive_folder, "agent_outputs", "id")) == 30
    assert written and set(written) == {0}, written


async def test_a_row_changed_after_it_was_prearchived_leaves_as_it_is_now(
    app, archive_folder, monkeypatch
) -> None:
    """archive-before-removal (FR-6), HSB-9: a row that changes between its pre-archive and the
    write lock leaves with the content it has when removed, and is no archive_conflict; a row
    that no longer meets the window then stays live and its pre-archived copy goes."""
    await _policy("agent_output", 1)
    old = PASS_NOW - timedelta(days=2)
    await _seed(*[_output(f"out-race-{i}", old) for i in range(3)])
    path = await _live_file()
    prearchive = history_archive.Archive.prearchive

    def racing(self, *args, **kwargs):
        inserted = prearchive(self, *args, **kwargs)
        live = sqlite3.connect(path, timeout=30)
        try:
            live.execute("UPDATE agent_outputs SET content = 'changed' WHERE id = 'out-race-0'")
            live.execute(
                "UPDATE agent_outputs SET timestamp = ? WHERE id = 'out-race-1'",
                (PASS_NOW.strftime("%Y-%m-%d %H:%M:%S.%f"),),
            )
            live.commit()
        finally:
            live.close()
        return inserted

    monkeypatch.setattr(history_archive.Archive, "prearchive", racing)
    report = (await history_retention.sweep(now=PASS_NOW, kinds=("agent_output",)))[PROJECT]
    assert report["agent_output"]["archive_state"] == "active"
    assert await _live("agent_outputs", "id") == {"out-race-1"}
    archived = _archived(archive_folder, "agent_outputs", "id")
    assert set(archived) == {"out-race-0", "out-race-2"}
    assert archived["out-race-0"]["content"] == "changed"


async def test_a_pass_starts_at_the_batch_size_the_last_one_reached(
    app, archive_folder, monkeypatch
) -> None:
    """paced-removal (FR-11): the next pass opens at the size the kind reached, not at the start
    size again, so a slow kind's every pass does not open with an over-long write lock."""
    monkeypatch.setattr(history_retention, "_batch_sizes", {"agent_output": 17})
    await _policy("agent_output", 1)
    await _seed(*[_output(f"out-start-{i}", PASS_NOW - timedelta(days=2)) for i in range(40)])
    sizes: list = []

    async def record(kind: str, keys: list) -> None:
        sizes.append(len(keys))

    monkeypatch.setattr(history_retention, "_before_batch", record)
    await history_retention.sweep(now=PASS_NOW, kinds=("agent_output",))
    assert sizes[0] == 17


def test_reads_under_the_write_lock_are_key_lookups_on_the_operators_statistics(tmp_path) -> None:
    """paced-removal (FR-11), HSB-9: on the operator's copy `ix_test_history_project_recorded`
    (migration 0198) has no `sqlite_stat1` row while the older indexes do, and the planner then
    answered a batch's re-read and the new-results read from it, walking every old result of the
    project under the write lock: 300 ms each for a batch of 10. Both must be key lookups."""
    from sqlalchemy import create_engine

    from hub.db.models import Base

    db_file = tmp_path / "plan.db"
    sync = create_engine(f"sqlite:///{db_file}")
    tables = [Base.metadata.tables[spec.table] for spec in history_retention.TABLES.values()]
    Base.metadata.create_all(sync, tables=tables)
    sync.dispose()
    connection = sqlite3.connect(str(db_file))
    try:
        connection.execute("ANALYZE")  # creates sqlite_stat1
        connection.execute("DELETE FROM sqlite_stat1")
        connection.executemany(
            "INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES (?, ?, ?)",
            [  # as the operator's copy has them (2026-11-29)
                ("test_history", "ix_test_history_run", "1820390 501"),
                ("test_history", "ix_test_history_test", "1506960 1001 1001 56 1"),
            ],
        )
        connection.commit()
        connection.execute("ANALYZE sqlite_schema")  # reload the statistics
        params = {"project_id": "p", "cutoff": "2026-11-28", "seen": 5}

        def plan(sql: str) -> str:
            sql = sql.replace(":keys", "(1, 2, 3)")
            return " | ".join(r[3] for r in connection.execute(f"EXPLAIN QUERY PLAN {sql}", params))

        for kind, spec in history_retention.TABLES.items():
            got = plan(history_retention.reread_sql(kind, columns_of(connection, spec.table)))
            assert "project_recorded" not in got and ("PRIMARY KEY" in got or "autoindex" in got), (
                kind,
                got,
            )
        got = plan(history_retention.NEW_RESULTS_SQL)
        assert "INTEGER PRIMARY KEY (rowid>?)" in got, got
    finally:
        connection.close()


def columns_of(connection: sqlite3.Connection, table: str) -> list:
    return [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]


async def test_a_test_that_starts_running_mid_pass_keeps_its_results(
    app, archive_folder, monkeypatch
) -> None:
    """flake-rates-unchanged (FR-4), with the floors applied in SQL (HSB-9): a test with nothing
    inside the window when the pass read its floors, which records a result while the pass runs,
    is held for the rest of the pass, so none of its results leave, while the others' still do."""
    monkeypatch.setattr(history_retention, "_batch_sizes", {"test_results": 10})
    await _policy("test_results", 1)
    old = PASS_NOW - timedelta(days=2)
    await _seed(*(_result("late", "t::late", old + timedelta(seconds=i)) for i in range(30)))
    await _seed(
        *(_result("late", "t::gone", old + timedelta(minutes=5, seconds=i)) for i in range(30))
    )
    started = []

    async def record_a_new_result(kind: str, keys: list) -> None:
        if not started:
            started.append(True)
            await _seed(_result("late", "t::late", PASS_NOW))

    monkeypatch.setattr(history_retention, "_before_batch", record_a_new_result)
    report = (await history_retention.sweep(now=PASS_NOW, kinds=("test_results",)))[PROJECT]
    async with async_session_factory() as db:
        left = dict(
            (
                await db.execute(
                    text(
                        "SELECT test_id, count(*) FROM test_history WHERE check_name = 'late'"
                        " GROUP BY test_id"
                    )
                )
            ).all()
        )
    # t::gone's newest result is the pass's starting maximum id, which never leaves (D5).
    assert left == {"t::late": 31, "t::gone": 1}
    assert report["test_results"]["removed"] == 29


# indexes-match-live (FR-7, D4)


def _index_defs(connection, table: str) -> dict:
    """Each index of *table* as (columns or expressions, WHERE clause), by index name."""
    out = {}
    for name, sql in connection.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? "
        "AND sql IS NOT NULL",
        (table,),
    ):
        body = re.sub(
            r"^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+(IF\s+NOT\s+EXISTS\s+)?", "", sql, flags=re.I
        )
        out[name] = re.sub(r"\s+", " ", body.split(" ON ", 1)[1].split(" ", 1)[1]).strip().lower()
    return out


def _row_hashes(path, tables) -> dict:
    """A content hash of every row of each table, keyed by table and row."""
    connection = sqlite3.connect(str(path))
    try:
        return {
            table: {
                repr(row[0]): hashlib.sha256(repr(row).encode()).hexdigest()
                for row in connection.execute(f"SELECT * FROM {table}")
            }
            for table in tables
        }
    finally:
        connection.close()


async def test_the_archive_gets_the_live_tables_indexes_without_the_live_lock(
    app, archive_folder, monkeypatch
) -> None:
    """indexes-match-live: an archive made with primary keys only, holding rows in all four
    tables, has after a pass each live index of them (expression and partial ones included), no
    archived row's content hash changes, and no index builds while the live write lock is held."""
    kinds = ("traces", "test_results", "agent_output", "event_log")
    tables = ("trace_spans", "test_history", "agent_outputs", "event_logs")
    for kind in kinds:
        await _policy(kind, 1, "archive")
    old = PASS_NOW - timedelta(days=3)
    await _seed(
        _span_row("span-ix", old),
        _result("check", "t::ix", old, id_=7),
        _result("check", "t::ix-new", PASS_NOW, id_=8),
        _output("out-ix", old),
        _event("evt-ix", old),
    )
    path = archive_folder / f"{PROJECT}.history.db"
    # The first pass builds no index: the archive it leaves has primary keys only.
    with monkeypatch.context() as bare:
        bare.setattr(history_archive.Archive, "bring_indexes_into_step", lambda self, s: None)
        report = (await history_retention.sweep(now=PASS_NOW, kinds=kinds))[PROJECT]
    assert all(report[k]["removed"] == 1 for k in kinds), report
    connection = sqlite3.connect(str(path))
    try:
        for table in tables:
            assert _index_defs(connection, table) == {}, table
    finally:
        connection.close()
    before = _row_hashes(path, tables)
    assert all(len(rows) == 1 for rows in before.values()), before

    # More rows to leave, so the next pass opens the archive and builds the indexes.
    await _seed(
        _span_row("span-ix2", old),
        _result("check", "t::ix2", old, id_=9),
        _result("check", "t::ix2-new", PASS_NOW, id_=10),
        _output("out-ix2", old),
        _event("evt-ix2", old),
    )
    free: list = []
    live = await _live_file()
    build = history_archive.Archive.bring_indexes_into_step

    def probing(self, statements) -> None:
        connection = sqlite3.connect(live, timeout=0, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("ROLLBACK")
            free.append(True)
        except sqlite3.OperationalError:
            free.append(False)
        finally:
            connection.close()
        build(self, statements)

    monkeypatch.setattr(history_archive.Archive, "bring_indexes_into_step", probing)
    report = (await history_retention.sweep(now=PASS_NOW, kinds=kinds))[PROJECT]
    assert all(report[k]["removed"] == 1 for k in kinds), {k: report[k]["removed"] for k in kinds}
    assert len(free) == len(kinds) and all(free), free

    archive = sqlite3.connect(str(path))
    liveconn = sqlite3.connect(live)
    try:
        for table in tables:
            wanted = _index_defs(liveconn, table)
            assert wanted, table
            assert set(_index_defs(archive, table).values()) >= set(wanted.values()), table
    finally:
        archive.close()
        liveconn.close()
    after = _row_hashes(path, tables)
    for table in tables:
        assert {k: v for k, v in after[table].items() if k in before[table]} == before[table]
        assert len(after[table]) == 2, table


def test_an_archive_index_is_if_not_exists_and_never_unique() -> None:
    sql = history_archive.archive_index_sql(
        "CREATE UNIQUE INDEX ix ON t (lower(a), b DESC) WHERE c IS NOT NULL"
    )
    assert sql == "CREATE INDEX IF NOT EXISTS ix ON t (lower(a), b DESC) WHERE c IS NOT NULL"
