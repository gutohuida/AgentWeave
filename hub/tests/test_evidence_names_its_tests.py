"""Evidence names its tests, the project says which files are tests, and a skip is recorded
(`evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible`, task
`schema-and-fields`: FR-1, FR-8, FR-13, D10, D11).

Real routes for the evidence and the settings, as the agent and the app call them; a real pytest
run writing its default xunit2 report for the skip; migration 0212 on a database at 0211.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from hub import check_history, project_checks, project_test_paths, quarantine
from hub.agent_auth import hash_run_token
from hub.db.engine import async_session_factory
from hub.db.models import (
    Agent,
    CheckTestOutcome,
    EvidenceProbe,
    Project,
    QuarantinedTest,
    Run,
)
from tests.test_migrations import _create_all_at, _downgrade_to, _run, _upgrade_to

from .test_evidence_carries_what_it_takes_to_judge_it import ready, record
from .test_landing_first_and_test_history import _pytest_check
from .test_migration_0151_the_hub_may_override_checks import _add_project, _columns
from .test_task_integration import BASE, linked_task

pytestmark = pytest.mark.asyncio

AGENT_LIST = "/api/v1/agent-actions/spec/evidence"
DEFAULTS = ["tests/**", "**/test_*", "**/*_test.*", "**/*.test.*", "**/*.spec.*"]


@pytest.fixture
async def builder():
    """A builder's run credential, as `test_evidence_carries_what_it_takes_to_judge_it` makes it."""
    async with async_session_factory() as session:
        session.add(Agent(id="ag-named-b", project_id="proj-test", name="builder"))
        session.add(
            Run(
                id="run-named-b",
                project_id="proj-test",
                agent="builder",
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token("aw_run_namedb-secret"),
            )
        )
        await session.commit()
    return {"Authorization": "Bearer aw_run_namedb-secret"}


MARKED = [{"id": "a", "expect": "fails_first"}, {"id": "b", "expect": "guard"}, {"id": "c"}]


async def _agent_listed(app, builder_headers) -> dict:
    """`list_evidence` as an agent calls it, by evidence id."""
    response = await app.get(AGENT_LIST, headers=builder_headers)
    assert response.status_code == 200, response.text
    return {row["id"]: row for row in response.json()["evidence"]}


async def _app_read(app, auth_headers, evidence_id: str) -> dict:
    """The evidence as the app reads it: its own route, in full (the paged list is summaries), and
    the requirement's list, which carries full views."""
    one = await app.get(f"{BASE}/spec/evidence/{evidence_id}", headers=auth_headers)
    assert one.status_code == 200, one.text
    listed = await app.get(
        f"{BASE}/spec/evidence", params={"identifier": "FR-1"}, headers=auth_headers
    )
    assert listed.status_code == 200, listed.text
    (row,) = [row for row in listed.json()["evidence"] if row["id"] == evidence_id]
    assert (row["tests"], row["probe"]) == (one.json()["tests"], one.json()["probe"])
    return one.json()


# --- FR-1: the tests a piece names, with their marks ---------------------------------------------


async def test_evidence_keeps_its_tests_and_marks_where_it_is_read(
    app, auth_headers, builder, tmp_path
):
    """evidence-keeps-tests-and-marks: a, b and c read fails_first, guard and fails_first in
    `list_evidence` and in the app; a piece recorded without tests names none."""
    await ready(app, auth_headers, builder, tmp_path)
    task = await linked_task(app, auth_headers)

    named = await record(app, builder, task_id=task, tests=MARKED)
    assert named.status_code == 201, named.text
    plain = await app.post(
        f"{BASE}/spec/evidence",
        json={"identifier": "FR-1", "summary": "looked at it", "task_id": task},
        headers=auth_headers,
    )
    assert plain.status_code == 201, plain.text

    expected = [
        {"id": "a", "expect": "fails_first"},
        {"id": "b", "expect": "guard"},
        {"id": "c", "expect": "fails_first"},
    ]
    agent_view = (await _agent_listed(app, builder))[named.json()["id"]]
    assert agent_view["tests"] == expected
    app_view = await _app_read(app, auth_headers, named.json()["id"])
    assert app_view["tests"] == expected
    # Named but not handed in yet: not probed, and not for want of tests.
    assert app_view["probe"]["state"] == "not_probed"
    assert app_view["probe"]["reason"] is None
    assert app_view["probe"]["results"] == []

    none_view = await _app_read(app, auth_headers, plain.json()["id"])
    assert none_view["tests"] == []
    assert none_view["probe"]["state"] == "not_probed"
    assert none_view["probe"]["reason"] == "no_tests"
    assert (await _agent_listed(app, builder))[plain.json()["id"]]["tests"] == []


async def test_the_operator_route_takes_tests_too(app, auth_headers, builder, tmp_path):
    await ready(app, auth_headers, builder, tmp_path)
    task = await linked_task(app, auth_headers)
    recorded = await app.post(
        f"{BASE}/spec/evidence",
        json={"identifier": "FR-1", "summary": "ran it", "task_id": task, "tests": MARKED[1:]},
        headers=auth_headers,
    )
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["tests"] == [
        {"id": "b", "expect": "guard"},
        {"id": "c", "expect": "fails_first"},
    ]


async def test_an_unknown_mark_is_refused_invalid_expect(app, auth_headers, builder, tmp_path):
    await ready(app, auth_headers, builder, tmp_path)
    task = await linked_task(app, auth_headers)

    refused = await record(app, builder, task_id=task, tests=[{"id": "a", "expect": "maybe"}])

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "invalid_expect"
    assert "fails_first" in refused.text and "guard" in refused.text
    listed = await app.get(f"{BASE}/spec/evidence", headers=auth_headers)
    assert listed.json()["evidence"] == [], "a refused piece records nothing"


async def test_more_than_fifty_tests_is_refused(app, auth_headers, builder, tmp_path):
    await ready(app, auth_headers, builder, tmp_path)
    task = await linked_task(app, auth_headers)

    fifty = [{"id": f"t{n}"} for n in range(50)]
    assert (await record(app, builder, task_id=task, tests=fifty)).status_code == 201
    refused = await record(app, builder, task_id=task, tests=[*fifty, {"id": "t50"}])

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "too_many_tests"


async def test_a_re_record_in_the_same_run_revises_the_tests(app, auth_headers, builder, tmp_path):
    await ready(app, auth_headers, builder, tmp_path)
    task = await linked_task(app, auth_headers)
    first = await record(app, builder, task_id=task, tests=[{"id": "a"}])
    again = await record(app, builder, task_id=task, tests=[{"id": "b", "expect": "guard"}])

    assert again.status_code == 200, again.text
    view = (await _agent_listed(app, builder))[first.json()["id"]]
    assert view["tests"] == [{"id": "b", "expect": "guard"}]


async def test_the_view_shows_the_newest_probe_flagged_first(app, auth_headers, builder, tmp_path):
    """The Contract's `probe`: the newest row is shown, each result flagged by its mark (FR-6),
    flagged results first and each group in the order recorded."""
    await ready(app, auth_headers, builder, tmp_path)
    task = await linked_task(app, auth_headers)
    tests = [
        {"id": "ff_failed"},
        {"id": "ff_passed"},
        {"id": "g_passed", "expect": "guard"},
        {"id": "ff_errored"},
        {"id": "g_failed", "expect": "guard"},
        {"id": "ff_not_run"},
        {"id": "g_errored", "expect": "guard"},
    ]
    evidence_id = (await record(app, builder, task_id=task, tests=tests)).json()["id"]
    outcomes = ["failed", "passed", "passed", "errored", "failed", "not_run", "errored"]
    results = [
        {"id": t["id"], "expect": t.get("expect", "fails_first"), "outcome": o}
        for t, o in zip(tests, outcomes, strict=True)
    ]
    started = datetime(2026, 12, 8, tzinfo=timezone.utc)
    async with async_session_factory() as db:
        db.add(
            EvidenceProbe(
                id="prb-old",
                project_id="proj-test",
                task_id=None,
                evidence_id=evidence_id,
                state="not_probed",
                reason="did_not_finish",
                detail="Hub restarted",
                started_at=started,
                ended_at=started,
            )
        )
        db.add(
            EvidenceProbe(
                id="prb-new",
                project_id="proj-test",
                task_id=None,
                evidence_id=evidence_id,
                tip_commit="b" * 40,
                base_commit="a" * 40,
                check_name="pytest",
                state="probed",
                results=results,
                started_at=started + timedelta(minutes=5),
                ended_at=started + timedelta(minutes=6),
            )
        )
        await db.commit()

    probe = (await _app_read(app, auth_headers, evidence_id))["probe"]

    assert (probe["state"], probe["reason"], probe["check"], probe["base_commit"]) == (
        "probed",
        None,
        "pytest",
        "a" * 40,
    )
    assert [(r["id"], r["flagged"]) for r in probe["results"]] == [
        ("ff_passed", True),
        ("ff_errored", True),
        ("g_failed", True),
        ("ff_not_run", True),
        ("g_errored", True),
        ("ff_failed", False),
        ("g_passed", False),
    ]
    assert (await _agent_listed(app, builder))[evidence_id]["probe"] == probe


# --- FR-13: the project's test paths -------------------------------------------------------------


async def test_test_paths_default_to_five_patterns_and_the_operator_changes_them(
    app, auth_headers, tmp_path
):
    """test-paths-default-and-change: a new project reads the five defaults; set to `spec/**`, a
    file under `spec/` is a test file and one under `tests/` is not."""
    created = await app.post(
        "/api/v1/projects/create",
        json={"path": str(tmp_path / "fresh"), "name": "Fresh"},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    url = f"/api/v1/projects/{created.json()['id']}/settings"

    read = await app.get(url, headers=auth_headers)
    assert read.status_code == 200, read.text
    assert read.json()["test_paths"] == DEFAULTS
    async with async_session_factory() as db:
        project = await db.get(Project, created.json()["id"])
        assert project.test_paths is None, "the defaults are stored as null"
        patterns = project_test_paths.patterns_of(project)
    assert patterns == DEFAULTS
    assert project_test_paths.is_test_file("tests/test_a.py", patterns)
    assert project_test_paths.is_test_file("src/widget.test.ts", patterns)
    assert not project_test_paths.is_test_file("spec/x.json", patterns)

    saved = await app.put(url, json={"test_paths": ["spec/**"]}, headers=auth_headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["test_paths"] == ["spec/**"]
    assert (await app.get(url, headers=auth_headers)).json()["test_paths"] == ["spec/**"]
    async with async_session_factory() as db:
        patterns = project_test_paths.patterns_of(await db.get(Project, created.json()["id"]))
    assert patterns == ["spec/**"]
    assert project_test_paths.is_test_file("spec/x.json", patterns)
    assert project_test_paths.is_test_file("spec\\deep\\y.py", patterns)
    assert not project_test_paths.is_test_file("tests/test_a.py", patterns)
    assert project_test_paths.among(["spec/a", "tests/b", "spec/c"], patterns) == [
        "spec/a",
        "spec/c",
    ]

    # Another setting saved leaves them; null goes back to the defaults, stored as null.
    other = await app.put(url, json={"hop_budget": 7}, headers=auth_headers)
    assert other.json()["test_paths"] == ["spec/**"]
    back = await app.put(url, json={"test_paths": None}, headers=auth_headers)
    assert back.status_code == 200, back.text
    assert back.json()["test_paths"] == DEFAULTS
    async with async_session_factory() as db:
        assert (await db.get(Project, created.json()["id"])).test_paths is None


async def test_an_empty_test_paths_list_is_refused(app, auth_headers):
    url = "/api/v1/projects/proj-test/settings"
    refused = await app.put(url, json={"test_paths": []}, headers=auth_headers)
    assert refused.status_code == 422, refused.text
    assert (await app.get(url, headers=auth_headers)).json()["test_paths"] == DEFAULTS


async def test_test_paths_is_a_proposable_setting(app, auth_headers):
    from hub import settings_registry

    spec = settings_registry._project_kind().proposable["test_paths"]
    assert (spec.value_type, spec.section) == ("list", "Checks")


# --- FR-8: a skipped test is recorded skipped ----------------------------------------------------

WITH_A_SKIP = """
import pytest


def test_runs():
    assert True


@pytest.mark.skip(reason="not today")
def test_skipped():
    assert False


def test_fails():
    assert 2 == 3
"""


async def test_a_skipped_test_has_a_history_row_with_outcome_skipped(app, tmp_path):
    """skipped-recorded: pytest's own xunit2 report marks one test skipped; its history row reads
    `skipped`, beside the passed and the failed one."""
    check = _pytest_check(tmp_path, "pytest", {"test_skip.py": WITH_A_SKIP})
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    result = project_checks.run_one(check_history.recording(check), cwd)
    taken = check_history.take(result)

    await check_history.record(
        project_id="proj-test",
        check_run_id="chk-skip",
        phase=check_history.PHASE_REVIEW,
        commit_sha="c" * 40,
        check_name="pytest",
        taken=taken,
        result=result,
    )

    async with async_session_factory() as db:
        rows = (
            await db.execute(
                select(CheckTestOutcome).where(CheckTestOutcome.check_run_id == "chk-skip")
            )
        ).scalars()
        outcomes = {row.test_id.rsplit("::", 1)[1]: row.outcome for row in rows}
    assert outcomes == {"test_runs": "passed", "test_skipped": "skipped", "test_fails": "failed"}


async def test_a_skip_counts_toward_no_flake_rate_and_moves_no_quarantine(app):
    """A skipped run did not run: it is not one of a test's runs for its rate, and a quarantined
    test's consecutive passes neither grow nor reset on it."""
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    async with async_session_factory() as db:
        for k, outcome in enumerate(["flipped"] + ["passed"] * 19 + ["skipped"] * 30):
            db.add(
                CheckTestOutcome(
                    project_id="proj-test",
                    check_name="pytest",
                    test_id="t::x",
                    file="",
                    outcome=outcome,
                    check_run_id=f"chk-{k}",
                    phase="review",
                    commit_sha="c" * 40,
                    recorded_at=now + timedelta(minutes=k),
                )
            )
        db.add(
            QuarantinedTest(
                id="qt-x",
                project_id="proj-test",
                check_name="pytest",
                test_id="t::x",
                flake_rate=0.05,
                flips=1,
                entered_at=now,
                passes=3,
            )
        )
        await db.commit()
        (rate,) = await check_history.flake_rates(db, "proj-test", test_id="t::x")
    assert (rate["runs"], rate["window_runs"], rate["flake_rate"]) == (20, 20, 0.05)

    await quarantine.after_recorded(
        project_id="proj-test",
        check_name="pytest",
        check_run_id="chk-later",
        rows=[("t::x", "", "skipped")],
    )
    async with async_session_factory() as db:
        assert (await db.get(QuarantinedTest, "qt-x")).passes == 3


# --- D10: migration 0212 -------------------------------------------------------------------------


def test_0212_adds_the_columns_and_the_table_and_round_trips(tmp_path: Path):
    """0212 runs on the operator's real data: it adds two null columns and a table, changes no
    existing value, and the downgrade removes only what it added."""
    db_file = tmp_path / "probes.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    _run(_create_all_at(db_url))
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0212')")
        conn.commit()
    _downgrade_to(db_url, "0211")
    with sqlite3.connect(db_file) as conn:
        assert "test_paths" not in _columns(conn, "projects")
        assert "tests" not in _columns(conn, "requirement_evidence")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert "evidence_probes" not in tables
        _add_project(conn, "proj-a")
        conn.commit()
        names = [row[1] for row in conn.execute("PRAGMA table_info(projects)")]
        before = conn.execute(f"SELECT {', '.join(names)} FROM projects").fetchall()

    _upgrade_to(db_url, "0212")

    with sqlite3.connect(db_file) as conn:
        assert _columns(conn, "projects") == set(names) | {"test_paths"}
        assert "tests" in _columns(conn, "requirement_evidence")
        assert conn.execute(f"SELECT {', '.join(names)} FROM projects").fetchall() == before
        assert conn.execute("SELECT test_paths FROM projects").fetchall() == [(None,)]
        assert {
            "id",
            "project_id",
            "task_id",
            "evidence_id",
            "tip_commit",
            "base_commit",
            "check_name",
            "state",
            "reason",
            "detail",
            "results",
            "started_at",
            "ended_at",
        } == _columns(conn, "evidence_probes")

    _downgrade_to(db_url, "0211")

    with sqlite3.connect(db_file) as conn:
        assert _columns(conn, "projects") == set(names)
        assert "tests" not in _columns(conn, "requirement_evidence")
        assert [row[0] for row in conn.execute("SELECT id FROM projects")] == ["proj-a"]
