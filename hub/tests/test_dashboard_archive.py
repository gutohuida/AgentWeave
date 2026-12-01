"""Dashboard queries read live and archive as one history (`dashboards-can-include-archived-
history`, task `queries-read-archive`: FR-1, FR-3 to FR-6 and FR-9).

The read-only and boundary tests come first (the design's hazard: the query authorizer gains a
second source). Archives are written the way the retention pass writes them
(`history_archive.Archive.open` and `bring_into_step`), with rows copied from the live tables.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import pytest
from sqlalchemy import text

from hub import dashboard_query, data_notes, history_archive, history_retention
from hub.dashboard_query import QueryRefused, query_reference, run_query
from hub.db.engine import async_session_factory
from hub.db.models import (
    AgentOutput,
    CheckTestOutcome,
    EventLog,
    HistoryPolicy,
    Project,
    TraceSpan,
)

from .test_vault import _run_headers

P = "proj-test"
Q = "proj-dqarch00002"
OP = f"/api/v1/projects/{P}/dashboards"
AA = "/api/v1/agent-actions/dashboards"

#: The four archived tables, each with its key and a text column a row is labelled in.
KEYS = {spec.table: spec.key for spec in history_retention.TABLES.values()}
LABEL = {
    "trace_spans": "name",
    "test_history": "test_id",
    "agent_outputs": "content",
    "event_logs": "event_type",
}
TABLES = sorted(KEYS)

# What each seeded row of a table is, by its number.
LIVE_ONLY = (0, 1)
ARCHIVE_ONLY = (2, 3)
BOTH = (4,)
CHANGED = (5,)


def _when(k: int) -> datetime:
    return datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=k)


def _key(table: str, pid: str, k: int) -> Any:
    if table == "test_history":
        return (2 if pid == Q else 1) * 100_000 + k
    return f"{pid[-5:]}{table[:2]}{k:04d}"


def _label(pid: str, k: int, changed: bool = False) -> str:
    return f"{pid}-row{k}" + ("-changed" if changed else "")


def _model(table: str, pid: str, k: int) -> Any:
    key, label, at = _key(table, pid, k), _label(pid, k), _when(k)
    if table == "trace_spans":
        return TraceSpan(
            span_id=key,
            trace_id="t" * 32,
            project_id=pid,
            name=label,
            operation="execute_tool",
            status="ok",
            start_time=at,
            end_time=at + timedelta(seconds=1),
            ended=True,
            trace_started_at=at,
            attributes={},
            events=[],
        )
    if table == "test_history":
        return CheckTestOutcome(
            id=key,
            project_id=pid,
            check_name="hub-tests",
            test_id=label,
            outcome="passed",
            check_run_id="tcr-1",
            phase="main",
            recorded_at=at,
        )
    if table == "agent_outputs":
        return AgentOutput(id=key, project_id=pid, agent="Builder", content=label, timestamp=at)
    return EventLog(id=key, project_id=pid, event_type=label, timestamp=at)


async def _live_file() -> str:
    return await dashboard_query._database_file()


async def _exec(sql: str, **params: Any) -> None:
    async with async_session_factory() as db:
        await db.execute(text(sql), params)
        await db.commit()


async def _rows(sql: str, **params: Any) -> List[List[Any]]:
    async with async_session_factory() as db:
        return [list(r) for r in (await db.execute(text(sql), params)).fetchall()]


async def _project(pid: str, folder: Optional[Path], previous: Optional[Path] = None) -> None:
    async with async_session_factory() as db:
        project = await db.get(Project, pid)
        if project is None:
            project = Project(id=pid, name=pid)
            db.add(project)
        project.history_archive_folder = str(folder) if folder is not None else None
        project.history_archive_previous = str(previous) if previous is not None else None
        await db.commit()


async def _mark_written(pid: str) -> None:
    """What a pass that archived every kind records: each kind archives, and its state."""
    async with async_session_factory() as db:
        for kind in history_retention.KINDS:
            row = await db.get(HistoryPolicy, (pid, kind))
            if row is None:
                db.add(
                    HistoryPolicy(
                        project_id=pid,
                        kind=kind,
                        action="archive",
                        archive_state=history_retention.WRITTEN,
                    )
                )
        await db.commit()


async def _pass(pid: str, now: datetime) -> Dict[str, dict]:
    """One real retention pass of every kind of *pid*."""
    async with async_session_factory() as db:
        project = await db.get(Project, pid)
    return {
        kind: await history_retention.sweep_kind(project, kind, now)
        for kind in history_retention.KINDS
    }


async def _stored_states(pid: str) -> Dict[str, Optional[str]]:
    rows = await _rows(
        "SELECT kind, archive_state FROM history_policies WHERE project_id = :p", p=pid
    )
    return {row[0]: row[1] for row in rows}


async def _seed_live(pid: str, numbers: Iterable[int]) -> None:
    async with async_session_factory() as db:
        for table in TABLES:
            for k in numbers:
                db.add(_model(table, pid, k))
        await db.commit()


def _live_columns(live_file: str, table: str) -> history_archive.Columns:
    connection = sqlite3.connect(live_file)
    try:
        rows = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
    finally:
        connection.close()
    return [(str(r[1]), str(r[2] or ""), int(r[5] or 0)) for r in rows]


async def _archive(folder: Path, pid: str, numbers: Iterable[int], owner: Optional[str] = None):
    """Copy rows *numbers* of *owner* (default *pid*) from the live tables into *pid*'s archive
    in *folder*, as the retention pass's `prearchive` does, and close it."""
    live = await _live_file()
    owner = owner or pid
    archive = history_archive.Archive.open(folder, pid, create_folder=True)
    try:
        connection = archive.connection
        for table in TABLES:
            columns = _live_columns(live, table)
            archive.bring_into_step(table, columns, None)
            keys = [_key(table, owner, k) for k in numbers]
            names = ", ".join(f'"{c[0]}"' for c in columns)
            connection.execute("ATTACH DATABASE ? AS live", (live,))
            try:
                marks = ", ".join("?" for _ in keys)
                connection.execute(
                    f'INSERT OR IGNORE INTO main."{table}" ({names}) SELECT {names} '
                    f'FROM live."{table}" WHERE "{KEYS[table]}" IN ({marks})',
                    keys,
                )
            finally:
                connection.execute("DETACH DATABASE live")
        archive.checkpoint()
    finally:
        archive.close()
    return folder / f"{pid}.history.db"


async def _forget_live(pid: str, numbers: Iterable[int]) -> None:
    for table in TABLES:
        for k in numbers:
            await _exec(f'DELETE FROM "{table}" WHERE "{KEYS[table]}" = :k', k=_key(table, pid, k))


async def _change_live(pid: str, numbers: Iterable[int]) -> None:
    for table in TABLES:
        for k in numbers:
            await _exec(
                f'UPDATE "{table}" SET "{LABEL[table]}" = :v WHERE "{KEYS[table]}" = :k',
                v=_label(pid, k, changed=True),
                k=_key(table, pid, k),
            )


async def _history(folder: Path, pid: str = P) -> Path:
    """*pid* with every kind of row: live only, archive only, in both, and in both but changed
    live after it was archived. Returns the archive file."""
    await _project(pid, folder)
    await _seed_live(pid, LIVE_ONLY + ARCHIVE_ONLY + BOTH + CHANGED)
    path = await _archive(folder, pid, ARCHIVE_ONLY + BOTH + CHANGED)
    await _forget_live(pid, ARCHIVE_ONLY)
    await _change_live(pid, CHANGED)
    await _mark_written(pid)
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def _live_state() -> Dict[str, List[List[Any]]]:
    return {t: await _rows(f'SELECT * FROM "{t}" ORDER BY "{KEYS[t]}"') for t in TABLES}


async def _count(pid: str, table: str) -> int:
    return (await run_query(pid, f'select count(*) from "{table}"'))["rows"][0][0]


async def _refused(sql: str, pid: str = P) -> QueryRefused:
    with pytest.raises(QueryRefused) as caught:
        await run_query(pid, sql)
    return caught.value


@pytest.fixture
def schema_names(monkeypatch) -> List[str]:
    """The per-query schema names, in the order they were drawn (live first, then archive)."""
    drawn: List[str] = []
    real = dashboard_query.secrets.token_hex

    def token_hex(n: int = 8) -> str:
        value = real(n)
        drawn.append(dashboard_query._SOURCE_PREFIX + value)
        return value

    monkeypatch.setattr(dashboard_query.secrets, "token_hex", token_hex)
    return drawn


# -------------------------------------------------------------------------- FR-3 (read-only)


WRITES = [
    "INSERT INTO trace_spans (span_id, trace_id, project_id, name, operation, status, start_time, "
    "ended, trace_started_at, attributes, events) VALUES ('x', 't', 'proj-test', 'n', 'o', 'ok', "
    "'2026-01-01', 1, '2026-01-01', '{}', '[]')",
    "REPLACE INTO agent_outputs (id, project_id, agent, content) VALUES ('x', 'proj-test', 'a', 'c')",
    "UPDATE test_history SET outcome = 'failed'",
    "DELETE FROM agent_outputs",
    "WITH x AS (SELECT 1) DELETE FROM event_logs",
    "CREATE TABLE event_logs_copy AS SELECT * FROM event_logs",
    "CREATE INDEX ix_x ON trace_spans (name)",
    "DROP TABLE event_logs",
    "DROP VIEW trace_spans",
    "ALTER TABLE test_history ADD COLUMN x TEXT",
    "ATTACH DATABASE 'file:trace_spans.db' AS trace_spans",
    "DETACH DATABASE trace_spans",
    "PRAGMA query_only = OFF",
    "PRAGMA table_info(trace_spans)",
    "VACUUM",
]


async def test_read_only_writes_are_refused_and_no_byte_changes(app, tmp_path, monkeypatch):
    """writes-refused-bytes-unchanged."""
    monkeypatch.chdir(tmp_path)
    path = await _history(tmp_path / "archives")
    sha, live = _sha(path), await _live_state()

    for sql in WRITES:
        refused = await _refused(sql)
        assert refused.code == "read_only", (sql, refused.message)
    for n in range(100):
        table = TABLES[n % len(TABLES)]
        assert (await run_query(P, f'select * from "{table}"'))["rows"]

    assert _sha(path) == sha
    assert await _live_state() == live
    assert not (tmp_path / "trace_spans.db").exists()


# ---------------------------------------------------------------------- FR-4 (boundary-holds)


async def test_boundary_no_way_around_the_views(app, tmp_path, monkeypatch, schema_names):
    """no-way-around-the-views."""
    folder = tmp_path / "archives"
    await _history(folder, P)
    await _history(folder, Q)
    # A row of Q's written into P's archive file: the scope clause still keeps it out.
    await _archive(folder, P, (4,), owner=Q)

    # A column made never-queryable that the archive's table carries.
    monkeypatch.setitem(
        dashboard_query.NOT_QUERYABLE_COLUMNS, ("agent_outputs", "content"), "a secret"
    )
    dashboard_query._exposed_tables.cache_clear()
    dashboard_query._reference_tables.cache_clear()
    try:
        await run_query(P, "select 1")
        live_schema, archive_schema = schema_names[-2:]
        refusals = [
            f"select * from {archive_schema}.trace_spans",
            f"select * from {archive_schema}.sqlite_master",
            f"select * from {archive_schema}.archive_schema",
            f'select * from "{archive_schema}"."event_logs"',
            f"select * from {live_schema}.trace_spans",
            f"insert into {archive_schema}.agent_outputs (id) values ('x')",
            f"delete from {archive_schema}.trace_spans",
            f"detach database {archive_schema}",
            "select * from archive_schema",
            "select count(*) from archive_schema",
            "select exists(select 1 from archive_schema)",
            "select table_name from archive_schema where table_name > ''",
            "select * from sqlite_master",
            "select * from sqlite_schema",
            "select * from temp.sqlite_master",
            "select content from agent_outputs",
            "select a.content from agent_outputs a",
            "update agent_outputs set content = 'x'",
        ]
        for sql in refusals:
            refused = await _refused(sql)
            assert refused.code == "not_queryable", (sql, refused.code, refused.message)
            assert Q not in refused.message

        every = await run_query(P, "select * from agent_outputs")
        assert "content" not in every["columns"]
        assert every["rows"] and Q not in json.dumps(every)
    finally:
        monkeypatch.undo()
        dashboard_query._exposed_tables.cache_clear()
        dashboard_query._reference_tables.cache_clear()

    for table in TABLES:
        result = await run_query(P, f'select * from "{table}"')
        assert Q not in json.dumps(result), table
        asked = await run_query(P, f"select count(*) from \"{table}\" where project_id = '{Q}'")
        assert asked["rows"] == [[0]], table


# ------------------------------------------------------------------------ FR-1 (one-history)


async def test_each_row_once_across_live_and_archive(app, tmp_path):
    """union-each-row-once."""
    await _history(tmp_path / "archives")
    expected = len(LIVE_ONLY) + len(ARCHIVE_ONLY) + len(BOTH) + len(CHANGED)
    for table in TABLES:
        label, key = LABEL[table], KEYS[table]
        result = await run_query(P, f'select "{key}", "{label}" from "{table}"')
        assert result["archive_note"] is None
        keys = [row[0] for row in result["rows"]]
        assert len(keys) == len(set(keys)) == expected, (table, keys)
        labels = {row[1] for row in result["rows"]}
        assert labels == {
            _label(P, k, changed=k in CHANGED) for k in LIVE_ONLY + ARCHIVE_ONLY + BOTH + CHANGED
        }, table
        assert _label(P, CHANGED[0]) not in labels
        assert await _count(P, table) == expected
        # Every column reads through, the archived rows' included.
        everything = await run_query(P, f'select * from "{table}"')
        assert everything["row_count"] == expected


# --------------------------------------------------------------- FR-5 (current-archive-only)


async def test_previous_archive_is_ignored(app, tmp_path):
    """previous-archive-ignored."""
    old, new = tmp_path / "old", tmp_path / "new"
    await _project(P, old)
    await _seed_live(P, range(10))
    await _archive(old, P, (0, 1, 2))
    await _forget_live(P, (0, 1, 2))
    await _project(P, new, previous=old)
    await _archive(new, P, (3, 4))
    await _forget_live(P, (3, 4))
    await _mark_written(P)
    for table in TABLES:
        result = await run_query(P, f'select "{LABEL[table]}" from "{table}"')
        assert result["row_count"] == 5 + 2, table
        assert {row[0] for row in result["rows"]} == {_label(P, k) for k in range(3, 10)}


# --------------------------------------------------------- FR-6 (archive-unreadable-note)


async def test_note_when_the_archive_file_is_removed(app, tmp_path):
    path = await _history(tmp_path / "archives")
    path.unlink()
    for table in TABLES:
        result = await run_query(P, f'select count(*) from "{table}"')
        assert result["rows"] == [[len(LIVE_ONLY) + len(BOTH) + len(CHANGED)]]
        assert result["archive_note"] == [
            {"table": t, "reason": "the archive file is missing"} for t in TABLES
        ]
        assert str(tmp_path) not in json.dumps(result["archive_note"])


async def test_note_when_the_archive_is_not_a_database(app, tmp_path):
    path = await _history(tmp_path / "archives")
    path.write_bytes(b"this is not a database " * 400)
    result = await run_query(P, "select count(*) from trace_spans")
    assert result["rows"] == [[len(LIVE_ONLY) + len(BOTH) + len(CHANGED)]]
    assert [n["table"] for n in result["archive_note"]] == TABLES
    assert all("could not be" in n["reason"] for n in result["archive_note"])


async def test_note_when_an_archive_table_lacks_a_live_column(app, tmp_path):
    path = await _history(tmp_path / "archives")
    connection = sqlite3.connect(str(path))
    try:
        connection.execute('ALTER TABLE agent_outputs DROP COLUMN "agent"')
        connection.commit()
    finally:
        connection.close()
    lacking = await run_query(P, "select count(*) from agent_outputs")
    assert lacking["rows"] == [[len(LIVE_ONLY) + len(BOTH) + len(CHANGED)]]
    assert lacking["archive_note"] == [
        {"table": "agent_outputs", "reason": "the archive's table lacks the live column agent"}
    ]
    # The other tables still read their archived rows.
    whole = len(LIVE_ONLY) + len(ARCHIVE_ONLY) + len(BOTH) + len(CHANGED)
    assert (await run_query(P, "select count(*) from trace_spans"))["rows"] == [[whole]]


async def test_note_is_null_for_a_project_that_never_archived(app, tmp_path):
    """A project on the default policies whose real passes found nothing old enough to archive:
    no archive file, and no note, after the passes as before them."""
    folder = tmp_path / "never"
    await _project(Q, folder)
    await _seed_live(Q, LIVE_ONLY)
    for _ in range(2):  # a second pass, after the first recorded its states
        report = await _pass(Q, _when(0) + timedelta(days=1))
        assert all(kind["removed"] == 0 for kind in report.values()), report
    assert not (folder / f"{Q}.history.db").exists()
    for table in TABLES:
        result = await run_query(Q, f'select count(*) from "{table}"')
        assert result["rows"] == [[len(LIVE_ONLY)]]
        assert result["archive_note"] is None, (table, await _stored_states(Q))
    # The settings still show the archiving kinds as active.
    async with async_session_factory() as db:
        project = await db.get(Project, Q)
        shown = await history_retention.settings_body(db, project)
    states = {k["kind"]: k["archive_state"] for k in shown["kinds"]}
    assert states == {
        "traces": "active",
        "test_results": "active",
        "agent_output": "active",
        "event_log": "unused",
    }


async def test_note_reads_states_stored_before_writes_were_recorded(app, tmp_path):
    """A plain `active` a pass stored before this rule, whether or not it wrote: with no archive
    file behind it, it is never-written (no note, before or after the next pass, which clears
    it); with its file there, the next pass keeps it as written."""
    folder = tmp_path / "stale"
    await _project(Q, folder)
    await _seed_live(Q, LIVE_ONLY)
    async with async_session_factory() as db:
        for kind in ("traces", "test_results", "agent_output"):
            db.add(HistoryPolicy(project_id=Q, kind=kind, archive_state="active"))
        await db.commit()
    assert (await run_query(Q, "select count(*) from trace_spans"))["archive_note"] is None
    await _pass(Q, _when(0) + timedelta(days=1))
    assert (await run_query(Q, "select count(*) from trace_spans"))["archive_note"] is None
    assert set((await _stored_states(Q)).values()) == {None, "unused"}

    # With the file there (an archive written by a pass from before this rule).
    await _archive(folder, Q, LIVE_ONLY)
    async with async_session_factory() as db:
        for kind in ("traces", "test_results", "agent_output"):
            (await db.get(HistoryPolicy, (Q, kind))).archive_state = "active"
        await db.commit()
    await _pass(Q, _when(0) + timedelta(days=1))
    states = await _stored_states(Q)
    assert {states[k] for k in ("traces", "test_results", "agent_output")} == {
        history_retention.WRITTEN
    }


async def test_note_is_null_when_a_first_pass_stops_before_writing(app, tmp_path):
    """A chosen folder that does not exist stops the first pass (`folder_missing`) with nothing
    written: the settings show it stopped, and no query says an archive is missing."""
    folder = tmp_path / "unmounted"
    await _project(Q, folder)
    await _seed_live(Q, LIVE_ONLY)
    report = await _pass(Q, datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert report["traces"]["archive_state"] == "stopped", report["traces"]
    assert (await _stored_states(Q))["traces"] == "stopped"
    for table in TABLES:
        result = await run_query(Q, f'select count(*) from "{table}"')
        assert result["archive_note"] is None, table


async def test_note_names_only_the_tables_a_real_pass_archived(app, tmp_path):
    """Default policies (event_log deletes): a real pass archives old rows; with the file then
    removed, the note names exactly the tables the archive held, never event_logs, and it stays
    through later passes that find nothing to archive."""
    folder = tmp_path / "real"
    folder.mkdir()
    await _project(Q, folder)
    await _seed_live(Q, LIVE_ONLY + ARCHIVE_ONLY)
    first = datetime(2026, 12, 1, tzinfo=timezone.utc)
    await _pass(Q, first)
    path = folder / f"{Q}.history.db"
    connection = sqlite3.connect(str(path))
    try:
        held = sorted(
            name
            for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if name in KEYS and connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
        )
    finally:
        connection.close()
    assert "trace_spans" in held and "event_logs" not in held, held
    assert (await run_query(Q, "select count(*) from trace_spans"))["archive_note"] is None

    path.unlink()
    note = (await run_query(Q, "select count(*) from trace_spans"))["archive_note"]
    assert [n["table"] for n in note] == held
    assert all(n["reason"] == "the archive file is missing" for n in note)

    # Later passes find nothing to archive and recreate no file: the loss is still reported.
    for hours in (1, 2):
        report = await _pass(Q, first + timedelta(hours=hours))
        assert all(kind["removed"] == 0 for kind in report.values()), report
        assert not path.exists()
        later = (await run_query(Q, "select count(*) from trace_spans"))["archive_note"]
        assert later == note, (hours, await _stored_states(Q))

    # A chosen folder holds no archive yet: its absence is not a lost archive.
    moved = tmp_path / "moved"
    moved.mkdir()
    async with async_session_factory() as db:
        project = await db.get(Project, Q)
        await history_retention.choose_archive_folder(db, project, str(moved))
    assert (await run_query(Q, "select count(*) from trace_spans"))["archive_note"] is None


# ------------------------------------------------------------------- every entry point (FR-1, 6)


async def test_entry_points_return_the_same_count_and_note(app, auth_headers, tmp_path):
    """every-entry-point: a panel through the dashboards route, run_dashboard and
    run_dashboard_query."""
    path = await _history(tmp_path / "archives")
    count = 'select count(*) as "Spans" from trace_spans'
    agent = await _run_headers("run-dqarch-1", "Builder")
    saved = await app.post(
        OP,
        json={
            "name": "Spans",
            "description": "",
            "panels": [{"title": "Spans", "query": count, "kind": "number"}],
        },
        headers=auth_headers,
    )
    assert saved.status_code == 201, saved.text
    dashboard_id = saved.json()["id"]

    async def answers() -> List[Dict[str, Any]]:
        panel = (await app.get(f"{OP}/{dashboard_id}/run", headers=auth_headers)).json()
        ran = (await app.get(f"{AA}/{dashboard_id}/run", headers=agent)).json()
        query = await app.post(f"{AA}/query", json={"sql": count}, headers=agent)
        assert query.status_code == 200, query.text
        return [panel["panels"][0], ran["panels"][0], query.json()]

    whole = len(LIVE_ONLY) + len(ARCHIVE_ONLY) + len(BOTH) + len(CHANGED)
    for answer in await answers():
        assert answer["rows"] == [[whole]] and answer["archive_note"] is None, answer

    path.unlink()
    notes = []
    for answer in await answers():
        assert answer["rows"] == [[whole - len(ARCHIVE_ONLY)]], answer
        notes.append(answer["archive_note"])
    assert notes[0] and notes[0] == notes[1] == notes[2]
    assert "trace_spans" in [n["table"] for n in notes[0]]


# ------------------------------------------------------------------- FR-9 (the reference says so)


def test_reference_mentions_the_archive_for_the_four_tables():
    """reference-mentions-archive."""
    reference = query_reference()
    tables = {t["name"]: t for t in reference["tables"]}
    for table in TABLES:
        assert "archived rows" in tables[table]["meaning"], table
    assert "archived rows" not in tables["tasks"]["meaning"]
    assert any("archived rows" in note for note in reference["notes"])
    trap = [t for t in reference["traps"] if "archived rows" in t["trap"]]
    assert trap and all(table in trap[0]["how"] for table in TABLES)
    assert all(table in data_notes.NOTE_TEXT for table in TABLES)
    said = json.dumps(reference).lower() + data_notes.NOTE_TEXT.lower()
    for claim in ("are gone", "no longer queryable", "not in queries", "only the retention window"):
        assert claim not in said.replace("not only the retention window", ""), claim
