"""The fails-on-base probe at hand-in, and the review held for it
(`evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible`, task `probe-and-gate`:
FR-2, FR-3, FR-4, FR-5, FR-7, FR-12, D5-D7).

Real git repositories and a real pytest check, as `test_project_checks_run.py` does: the check's
re-run command turns the report's `classname::name` ids back into pytest node ids, as the
acceptance drive's does. Evidence is recorded through the agent's own route, and the probe is
started where a hand-in starts it, `project_checks.request_run`.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from sqlalchemy import select

from hub import evidence_probe, project_checks, review_on_completion
from hub.agent_auth import hash_run_token
from hub.db.engine import async_session_factory
from hub.db.models import Agent, EvidenceProbe, Run, Task
from hub.worktrees import task_branch_name

from .test_evidence_carries_what_it_takes_to_judge_it import ready, record
from .test_task_integration import BASE, approve, git, linked_task

pytestmark = pytest.mark.asyncio

PY = f'"{sys.executable}"'
#: The check's script, kept on main (so on the old code too): its re-run turns each
#: `classname::name` id into a pytest node id.
RUNCHECK = r"""import subprocess, sys
args = sys.argv[1:]
targets = []
if args[:1] == ["--rerun"]:
    for t in args[1:]:
        mod, name = t.split("::", 1)
        targets.append(mod.replace(".", "/") + ".py::" + name)
run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                      "--junitxml=report.xml", *targets])
sys.exit(run.returncode)
"""
CHECK = {
    "name": "tests",
    "command": f"{PY} runcheck.py",
    "timeout_seconds": 120,
    "report_path": "report.xml",
    "rerun_command": f"{PY} runcheck.py --rerun {{tests}}",
}
CALC_MAIN = "def f(x):\n    return x + 1\n"
CALC_BRANCH = "def f(x):\n    if x < 0:\n        return 0\n    return x + 1\n"
TESTS_MAIN = "from src.calc import f\n\n\ndef test_old():\n    assert f(1) == 2\n"
TESTS_BRANCH = (
    "import pytest\n\nfrom src.calc import f\n\n\n"
    "@pytest.fixture\ndef broken():\n    raise RuntimeError('no helper on the old code')\n\n\n"
    "def test_old():\n    assert f(1) == 2\n\n\n"
    "def test_new_behaviour():\n    assert f(-5) == 0\n\n\n"
    "def test_vacuous():\n    assert f(1) == 2\n\n\n"
    "def test_guard():\n    assert f(5) == 6\n\n\n"
    "def test_errored(broken):\n    assert f(-5) == 0\n"
)
MODULE = "tests.test_calc"
NAMED = [
    {"id": f"{MODULE}::test_new_behaviour", "expect": "fails_first"},
    {"id": f"{MODULE}::test_vacuous"},
    {"id": f"{MODULE}::test_guard", "expect": "guard"},
    {"id": f"{MODULE}::test_errored"},
]


def _commit(root: Path, files: dict, message: str, *, delete=()) -> str:
    for name, body in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body, encoding="utf-8")
        git(root, "add", name)
    for name in delete:
        git(root, "rm", "-q", name)
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD").stdout.strip()


def _main_and_branch(root: Path, task_id: str) -> tuple:
    """Main holds `f`, its tests and the check's script; the task's branch changes `f` and the
    tests, adds a test file and deletes one. Returns (main tip, branch tip); main is checked out."""
    main = _commit(
        root,
        {
            "runcheck.py": RUNCHECK,
            "pytest.ini": "[pytest]\npythonpath = .\njunit_family = xunit2\n",
            "src/__init__.py": "",
            "src/calc.py": CALC_MAIN,
            "tests/__init__.py": "",
            "tests/test_calc.py": TESTS_MAIN,
            "tests/test_gone.py": "def test_gone():\n    pass\n",
        },
        "main: f and its tests",
    )
    git(root, "checkout", "-q", "-b", task_branch_name(task_id))
    tip = _commit(
        root,
        {
            "src/calc.py": CALC_BRANCH,
            "tests/test_calc.py": TESTS_BRANCH,
            "tests/test_more.py": "def test_more():\n    pass\n",
            "spec/test_spec_side.py": "def test_side():\n    pass\n",
        },
        "the change and its tests",
        delete=("tests/test_gone.py",),
    )
    git(root, "checkout", "-q", "main")
    return main, tip


async def _checks(*checks):
    from hub.db.models import Project

    async with async_session_factory() as session:
        (await session.get(Project, "proj-test")).checks = list(checks)
        await session.commit()


async def _handed_in_work(app, auth_headers, builder, tmp_path, *, tests=NAMED, **evidence):
    """A task whose branch holds the change, with test evidence recorded naming *tests*."""
    await ready(app, auth_headers, builder, tmp_path)
    task = await linked_task(app, auth_headers)
    _main_and_branch(tmp_path, task)
    body = {"task_id": task, "command": "py -3.11 -m pytest", **evidence}
    if tests is not None:
        body["tests"] = tests
    recorded = await record(app, builder, **body)
    assert recorded.status_code == 201, recorded.text
    return task, recorded.json()["id"]


async def _hand_in(task_id: str) -> None:
    """What a hand-in does: request the task's check run, which starts its probe; then wait."""
    await project_checks.request_run("proj-test", task_id)
    await project_checks.drain()


async def _rows(task_id: str):
    async with async_session_factory() as session:
        return list(
            (
                await session.execute(
                    select(EvidenceProbe)
                    .where(EvidenceProbe.task_id == task_id)
                    .order_by(EvidenceProbe.started_at)
                )
            ).scalars()
        )


async def _probe_read(app, auth_headers, evidence_id: str) -> dict:
    one = await app.get(f"{BASE}/spec/evidence/{evidence_id}", headers=auth_headers)
    assert one.status_code == 200, one.text
    return one.json()["probe"]


async def _status(task_id: str, status: str) -> None:
    async with async_session_factory() as session:
        (await session.get(Task, task_id)).status = status
        await session.commit()


@pytest.fixture
async def builder():
    """A builder's run credential, as `test_task_integration` makes it."""
    async with async_session_factory() as session:
        session.add(Agent(id="ag-probe-b", project_id="proj-test", name="builder"))
        session.add(
            Run(
                id="run-probe-b",
                project_id="proj-test",
                agent="builder",
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token("aw_run_probeb-secret"),
            )
        )
        await session.commit()
    return {"Authorization": "Bearer aw_run_probeb-secret"}


@pytest.fixture
def spy(monkeypatch):
    """Every command the Hub's check runner executes, with the directory it ran in."""
    ran = []
    real = project_checks.run_one

    def recording(check, cwd, owner=None):
        ran.append((check["command"], Path(cwd)))
        return real(check, cwd, owner)

    monkeypatch.setattr(project_checks, "run_one", recording)
    return ran


@pytest.fixture
def staffed(monkeypatch):
    """The reviews asked for: each `review_on_completion.staff_review` call's task."""
    asked = []

    async def asking(project_id, task_id, ending_run_id=None):
        asked.append(task_id)
        return None

    monkeypatch.setattr(review_on_completion, "staff_review", asking)
    return asked


@pytest.fixture
def checks_passed(monkeypatch):
    """The task's checks have passed: only the probe can hold its review."""

    async def passed(session, task):
        return None

    monkeypatch.setattr(project_checks, "_checks_wait", passed)


# --- FR-2: the tree --------------------------------------------------------------------------------


async def test_the_probe_tree_is_the_old_code_with_the_branchs_tests(app, tmp_path):
    """probe-tree-is-old-code-with-new-tests."""
    from .test_task_integration import make_repo

    make_repo(tmp_path)
    task = "task-0b0e00000001"
    main, tip = _main_and_branch(tmp_path, task)
    base = evidence_probe.merge_base(tmp_path, tip, "main")
    assert base == main

    path, laid = evidence_probe.build_tree(
        tmp_path, task, base, tip, list(evidence_probe.project_test_paths.DEFAULT_TEST_PATHS)
    )
    try:
        assert path != project_checks._checkout_path(tmp_path, task), "the probe's own checkout"
        assert (path / "src" / "calc.py").read_text(encoding="utf-8") == CALC_MAIN
        assert (path / "tests" / "test_calc.py").read_text(encoding="utf-8") == TESTS_BRANCH
        assert (path / "tests" / "test_more.py").is_file(), "a test file the branch added"
        assert not (path / "tests" / "test_gone.py").exists(), "a test file the branch deleted"
        assert "src/calc.py" not in laid
    finally:
        project_checks._remove_checkout(tmp_path, path)

    # The project's own patterns decide (FR-13): `spec/**` lays `spec/`, and `tests/` stays old.
    path, laid = evidence_probe.build_tree(tmp_path, task, base, tip, ["spec/**"])
    try:
        assert laid == ["spec/test_spec_side.py"]
        assert (path / "spec" / "test_spec_side.py").is_file()
        assert (path / "tests" / "test_calc.py").read_text(encoding="utf-8") == TESTS_MAIN
    finally:
        project_checks._remove_checkout(tmp_path, path)


# --- FR-4: one outcome each, from the report --------------------------------------------------------


async def test_each_named_test_has_one_outcome_from_the_junit_report(tmp_path):
    """outcomes-from-junit: x failed, y errored, z passed, w not run -- and a skip did not run."""
    report = project_checks.parse_report(
        '<?xml version="1.0"?><testsuites><testsuite>'
        '<testcase classname="m" name="x"><failure message="assert 1 == 2"/></testcase>'
        '<testcase classname="m" name="y"><error message="fixture broke"/></testcase>'
        '<testcase classname="m" name="z"/>'
        '<testcase classname="m" name="s"><skipped/></testcase>'
        '<testcase classname="m" name="both"><error/></testcase>'
        '<testcase classname="m" name="both"><failure/></testcase>'
        "</testsuite></testsuites>",
        tmp_path,
    )
    named = [{"id": f"m::{n}", "expect": "fails_first"} for n in ("x", "y", "z", "w", "s", "both")]
    outcomes = {r["id"]: r["outcome"] for r in evidence_probe.results_of(report, named)}
    assert outcomes == {
        "m::x": "failed",
        "m::y": "errored",
        "m::z": "passed",
        "m::w": "not_run",
        "m::s": "not_run",
        "m::both": "failed",
    }
    # The check's own verdict is unchanged: an error still fails it.
    assert set(report.failing) == {"m::x", "m::y", "m::both"}


# --- FR-2, FR-3, FR-4: a real hand-in -------------------------------------------------------------


async def test_a_hand_in_probes_the_named_tests_on_the_old_code(
    app, auth_headers, builder, tmp_path, spy
):
    """drive-probe-and-test-edits-fire's probe half, and probe-executes-only-rerun-command: the
    evidence's own command is `echo pwned > marker`; only the check's re-run command runs."""
    task, evidence = await _handed_in_work(
        app, auth_headers, builder, tmp_path, command="echo pwned > marker"
    )
    await _checks(CHECK)

    await _hand_in(task)

    [row] = await _rows(task)
    assert row.state == "probed", (row.reason, row.detail)
    assert row.base_commit == git(tmp_path, "rev-parse", "main").stdout.strip()
    assert row.tip_commit == git(tmp_path, "rev-parse", task_branch_name(task)).stdout.strip()
    assert row.check_name == "tests" and row.ended_at is not None
    outcomes = {r["id"].split("::")[1]: r["outcome"] for r in row.results}
    assert outcomes == {
        "test_new_behaviour": "failed",
        "test_vacuous": "passed",
        "test_guard": "passed",
        "test_errored": "errored",
    }

    # FR-3: one command ran, the check's re-run command with the named ids, in the probe's own
    # checkout; the evidence's command never ran anywhere.
    [(command, cwd)] = spy
    ids = " ".join(f'"{t["id"]}"' if sys.platform == "win32" else t["id"] for t in NAMED)
    assert command == CHECK["rerun_command"].replace("{tests}", ids)
    assert cwd == evidence_probe.checkout_path(tmp_path, task)
    assert not cwd.exists(), "the probe's checkout is removed"
    assert not list(tmp_path.rglob("marker")) and not (Path.cwd() / "marker").exists()

    # Read where the evidence is read, flagged first.
    probe = await _probe_read(app, auth_headers, evidence)
    assert probe["state"] == "probed"
    assert [(r["id"].split("::")[1], r["flagged"]) for r in probe["results"]] == [
        ("test_vacuous", True),
        ("test_errored", True),
        ("test_new_behaviour", False),
        ("test_guard", False),
    ]

    # Once per hand-in: the same tip asked again (main moving, a re-run) probes nothing again.
    await _hand_in(task)
    assert len(await _rows(task)) == 1 and len(spy) == 1


async def test_the_probe_waits_for_a_check_slot(app, auth_headers, builder, tmp_path, spy):
    """probe-takes-a-check-slot: with concurrency 1 and the slot held, the probe waits, then
    runs."""
    task, _ = await _handed_in_work(app, auth_headers, builder, tmp_path)
    await _checks(CHECK)
    project_checks.set_check_concurrency(1)
    try:
        async with project_checks.check_slot():
            await project_checks.request_run("proj-test", task)
            await asyncio.sleep(0.5)
            [row] = await _rows(task)
            assert row.state == "running" and spy == [], "nothing runs while the slot is held"
        await project_checks.drain()
    finally:
        project_checks.set_check_concurrency(None)
    [row] = await _rows(task)
    assert row.state == "probed" and len(spy) == 1


# --- FR-5: not probed says why -------------------------------------------------------------------


async def test_evidence_naming_no_tests_reads_no_tests_named(
    app, auth_headers, builder, tmp_path, spy
):
    """not-probed-reasons (1 of 4), and nothing-to-probe-not-held."""
    task, evidence = await _handed_in_work(app, auth_headers, builder, tmp_path, tests=None)
    await _checks(CHECK)
    await _hand_in(task)
    assert await _rows(task) == [] and spy == []
    probe = await _probe_read(app, auth_headers, evidence)
    assert (probe["state"], probe["reason"]) == ("not_probed", "no_tests")
    async with async_session_factory() as session:
        assert await evidence_probe.review_wait(session, await session.get(Task, task)) is None


async def test_a_check_without_a_rerun_command_reads_no_rerun_check(
    app, auth_headers, builder, tmp_path, spy
):
    """not-probed-reasons (2 of 4)."""
    task, evidence = await _handed_in_work(app, auth_headers, builder, tmp_path)
    await _checks({k: v for k, v in CHECK.items() if k != "rerun_command"})
    await _hand_in(task)
    probe = await _probe_read(app, auth_headers, evidence)
    assert (probe["state"], probe["reason"]) == ("not_probed", "no_rerun_check")
    assert "no re-run command reporting per-test results" in probe["detail"]
    assert [command for command, _ in spy if "--rerun" in command] == []


async def test_an_id_with_a_double_quote_on_windows_reads_id_not_passable(
    app, auth_headers, builder, tmp_path, spy, monkeypatch
):
    """not-probed-reasons (3 of 4)."""
    from hub import pty_runner

    monkeypatch.setattr(pty_runner, "IS_WINDOWS", True)
    quoted = [{"id": f'{MODULE}::test_x["a"]'}, {"id": f"{MODULE}::test_guard"}]
    task, evidence = await _handed_in_work(app, auth_headers, builder, tmp_path, tests=quoted)
    await _checks(CHECK)
    await _hand_in(task)
    probe = await _probe_read(app, auth_headers, evidence)
    assert (probe["state"], probe["reason"]) == ("not_probed", "id_not_passable")
    assert 'test_x["a"]' in probe["detail"]
    assert [command for command, _ in spy if "--rerun" in command] == []


async def test_a_probe_past_the_checks_time_limit_reads_did_not_finish(
    app, auth_headers, builder, tmp_path, staffed
):
    """not-probed-reasons (4 of 4): the time limit ends it, and the review is released."""
    task, evidence = await _handed_in_work(app, auth_headers, builder, tmp_path)
    await _status(task, "completed")
    slow = {
        **CHECK,
        "timeout_seconds": 2,
        "rerun_command": f'{PY} -c "import time; time.sleep(60)" {{tests}}',
    }
    await _checks(slow)
    await _hand_in(task)
    probe = await _probe_read(app, auth_headers, evidence)
    assert (probe["state"], probe["reason"]) == ("not_probed", "did_not_finish")
    assert probe["detail"].startswith("time limit")
    assert staffed == [task]


# --- FR-12: the review waits for the probe, and every ending releases it ---------------------------


async def test_the_review_is_held_while_the_probe_runs_and_asked_for_when_it_ends(
    app, auth_headers, builder, tmp_path, staffed, checks_passed
):
    """review-held-then-released: the checks have passed and the probe is still running (held
    behind a check slot); no review is asked for until it records its outcomes."""
    task, _ = await _handed_in_work(app, auth_headers, builder, tmp_path)
    await _status(task, "completed")
    await _checks(CHECK)
    project_checks.set_check_concurrency(1)
    try:
        async with project_checks.check_slot():
            await project_checks.request_run("proj-test", task)
            await asyncio.sleep(0.2)
            async with async_session_factory() as session:
                wait = await project_checks.review_wait(session, await session.get(Task, task))
            assert wait is not None and wait.reason == evidence_probe.RUNNING_REASON
            assert not wait.needs_a_run and not wait.returns_the_work
            assert staffed == []
        await project_checks.drain()
    finally:
        project_checks.set_check_concurrency(None)
    [row] = await _rows(task)
    assert row.state == "probed"
    assert staffed == [task]
    async with async_session_factory() as session:
        assert await project_checks.review_wait(session, await session.get(Task, task)) is None


async def test_taking_the_work_into_review_while_the_probe_runs_is_refused_checks_pending(
    app, auth_headers, builder, tmp_path, checks_passed
):
    """The Contract's review gate: an agent's move into review is refused `checks_pending` with
    the probe's reason, as an undecided check's is."""
    from hub.task_transition_service import ChecksPendingError

    task, evidence = await _handed_in_work(app, auth_headers, builder, tmp_path)
    async with async_session_factory() as session:
        session.add(
            EvidenceProbe(
                id="prb-running0001",
                project_id="proj-test",
                task_id=task,
                evidence_id=evidence,
                state="running",
            )
        )
        await session.commit()
        held = await session.get(Task, task)
        wait = await project_checks.review_wait(session, held)
    refusal = ChecksPendingError(held, wait)
    assert refusal.refusal.code == "checks_pending"
    assert "the fails-on-base probe is running" in str(refusal)


async def test_a_probe_that_faults_releases_the_review(
    app, auth_headers, builder, tmp_path, staffed, checks_passed, monkeypatch
):
    """broken-probe-releases-review."""

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(evidence_probe, "build_tree", broken)
    task, evidence = await _handed_in_work(app, auth_headers, builder, tmp_path)
    await _status(task, "completed")
    await _checks(CHECK)
    await _hand_in(task)

    probe = await _probe_read(app, auth_headers, evidence)
    assert (probe["state"], probe["reason"]) == ("not_probed", "did_not_finish")
    assert probe["detail"].startswith("Hub fault") and "disk full" in probe["detail"]
    assert staffed == [task]
    async with async_session_factory() as session:
        assert await project_checks.review_wait(session, await session.get(Task, task)) is None


async def test_a_probe_left_running_by_a_stopped_hub_ends_at_the_next_start(
    app, auth_headers, builder, tmp_path, checks_passed
):
    """D5: a Hub restart ends a running probe `did_not_finish`, so no review is stranded."""
    task, evidence = await _handed_in_work(app, auth_headers, builder, tmp_path)
    async with async_session_factory() as session:
        session.add(
            EvidenceProbe(
                id="prb-leftover001",
                project_id="proj-test",
                task_id=task,
                evidence_id=evidence,
                state="running",
            )
        )
        await session.commit()

    assert await evidence_probe.end_leftover_probes() == 1

    probe = await _probe_read(app, auth_headers, evidence)
    assert (probe["state"], probe["reason"]) == ("not_probed", "did_not_finish")
    assert probe["detail"].startswith("Hub restarted")
    async with async_session_factory() as session:
        assert await project_checks.review_wait(session, await session.get(Task, task)) is None


# --- FR-7: the probe only informs ------------------------------------------------------------------


async def test_a_flagged_probe_refuses_no_hand_in_decision_or_approval(
    app, auth_headers, builder, tmp_path
):
    """flag-refuses-nothing: with a contradiction flagged, the hand-in, the evidence's acceptance
    and the approval each succeed."""
    task, evidence = await _handed_in_work(app, auth_headers, builder, tmp_path)
    async with async_session_factory() as session:
        session.add(
            EvidenceProbe(
                id="prb-flagged0001",
                project_id="proj-test",
                task_id=task,
                evidence_id=evidence,
                state="probed",
                results=[
                    {"id": f"{MODULE}::test_vacuous", "expect": "fails_first", "outcome": "passed"}
                ],
            )
        )
        await session.commit()
    assert (await _probe_read(app, auth_headers, evidence))["results"][0]["flagged"] is True

    accepted = await app.post(
        f"{BASE}/spec/evidence/{evidence}/decision",
        json={"decision": "accepted"},
        headers=auth_headers,
    )
    assert accepted.status_code == 200, accepted.text
    approved = await approve(app, auth_headers, task)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
