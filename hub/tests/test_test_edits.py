"""The reviewer's briefing shows what the probe found and what the change did to the tests
(`evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible`, task
`reviewer-briefing-sections`: FR-6, FR-9, FR-10, FR-11, D9, the Contract).

The sections are composed by `briefing_test_edits` over real rows: `evidence_probes` as the probe
writes them, `test_history` in the order `check_history.record` writes it (report order, ascending
id) with `file` empty as pytest's xunit2 report gives it, and a real git repository for the removed
lines. The last test renders a real review turn's context through the trigger route.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from hub import briefing_test_edits, worktrees
from hub.db.engine import async_session_factory
from hub.db.models import (
    CheckTestOutcome,
    EvidenceProbe,
    Project,
    RequirementEvidence,
    SpecDocument,
    SpecRequirement,
    Task,
    TaskCheckRun,
)

from .test_agent_trigger import _await_background_run, _fake_pty, _git, _init_repo
from .test_review_turn import (
    _REAL_ENSURE_REVIEW_CHECKOUT,
    _author_commit,
    _reviewable_task,
    _roster,
    _trigger_review,
)

NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
BASE = "/api/v1/projects/proj-test/project"

#: The check D6 chooses: a JUnit report and a re-run command taking `{tests}`.
CHECK = {
    "name": "pytest",
    "command": "pytest --junitxml=report.xml",
    "report_path": "report.xml",
    "rerun_command": "pytest {tests} --junitxml=report.xml",
    "phase": "review",
}


async def _task(*, checks=None, main_branch="main", task_id="task-te"):
    """A task of a document, with one requirement, in `proj-test`."""
    async with async_session_factory() as session:
        project = await session.get(Project, "proj-test")
        project.checks = checks
        project.main_branch = main_branch
        session.add(
            SpecDocument(
                id="doc-te",
                project_id="proj-test",
                path="spec/changes/te/spec.json",
                title="Test edits",
                phase="approved",
                kind="change-spec",
            )
        )
        session.add(
            SpecRequirement(
                id="req-te",
                project_id="proj-test",
                document_id="doc-te",
                identifier="FR-1",
                key="fr-1",
                digest="d" * 64,
            )
        )
        session.add(Task(id=task_id, project_id="proj-test", title="Change f", status="completed"))
        await session.commit()
    return task_id


async def _evidence(evidence_id, tests, *, task_id="task-te", kind="test_result", minutes=5):
    async with async_session_factory() as session:
        session.add(
            RequirementEvidence(
                id=evidence_id,
                project_id="proj-test",
                requirement_id="req-te",
                task_id=task_id,
                digest="d" * 64,
                kind=kind,
                actor_kind="agent",
                actor="builder",
                summary="ran the tests",
                tests=tests,
                produced_at=NOW - timedelta(minutes=minutes),
            )
        )
        await session.commit()


async def _probe(evidence_id, results, *, state="probed", reason=None, detail=None):
    async with async_session_factory() as session:
        session.add(
            EvidenceProbe(
                id=f"probe-{evidence_id}",
                project_id="proj-test",
                task_id="task-te",
                evidence_id=evidence_id,
                tip_commit="b" * 40,
                base_commit="a" * 40,
                check_name="pytest",
                state=state,
                reason=reason,
                detail=detail,
                results=results,
                started_at=NOW,
                ended_at=NOW,
            )
        )
        await session.commit()


async def _history(run_id, phase, rows, *, commit_sha=None):
    """One check run's `test_history`, written in report order as `check_history.record` does."""
    async with async_session_factory() as session:
        for test, outcome in rows:
            session.add(
                CheckTestOutcome(
                    project_id="proj-test",
                    check_name="pytest",
                    test_id=test,
                    file="",
                    outcome=outcome,
                    check_run_id=run_id,
                    phase=phase,
                    commit_sha=commit_sha,
                    recorded_at=NOW,
                )
            )
            await session.flush()
        await session.commit()


async def _task_check_run(run_id, task_id="task-te"):
    async with async_session_factory() as session:
        session.add(
            TaskCheckRun(
                id=run_id,
                project_id="proj-test",
                task_id=task_id,
                main_sha="a" * 40,
                target_shas=[],
                state="passed",
                results=[],
                started_at=NOW,
                ended_at=NOW,
            )
        )
        await session.commit()


async def _sections(task_id="task-te", *, repo=None, tip=None):
    async with async_session_factory() as session:
        task = await session.get(Task, task_id)
        return await briefing_test_edits.briefing_lines(session, task, repo=repo, tip=tip)


def _section(lines, heading):
    """The lines under *heading*, up to the next `## ` heading."""
    start = lines.index(heading) + 1
    rest = lines[start:]
    end = next((i for i, line in enumerate(rest) if line.startswith("## ")), len(rest))
    return [line for line in rest[:end] if line]


# --- FR-6: contradictions flagged, first ---------------------------------------------------------


async def test_contradictions_are_flagged_first_in_the_briefing_and_the_evidence(app, auth_headers):
    """contradictions-flagged-first: fails-first passed, errored and not run, and guard failed and
    errored, are flagged and first; fails-first failed and guard passed are shown, not flagged."""
    await _task()
    recorded = [
        ("ff_failed", "fails_first", "failed"),
        ("ff_passed", "fails_first", "passed"),
        ("ff_errored", "fails_first", "errored"),
        ("ff_not_run", "fails_first", "not_run"),
        ("g_passed", "guard", "passed"),
        ("g_failed", "guard", "failed"),
        ("g_errored", "guard", "errored"),
    ]
    await _evidence("ev-te", [{"id": t, "expect": e} for t, e, _ in recorded])
    await _probe("ev-te", [{"id": t, "expect": e, "outcome": o} for t, e, o in recorded])

    probe = _section(await _sections(), briefing_test_edits.PROBE_HEADING)
    where = "(FR-1, `ev-te`)"
    assert probe == [
        f"- FLAGGED ff_passed (fails_first): passed on the old code {where}",
        f"- FLAGGED ff_errored (fails_first): errored on the old code {where}",
        f"- FLAGGED ff_not_run (fails_first): not_run on the old code {where}",
        f"- FLAGGED g_failed (guard): failed on the old code {where}",
        f"- FLAGGED g_errored (guard): errored on the old code {where}",
        f"- ff_failed (fails_first): failed {where}",
        f"- g_passed (guard): passed {where}",
    ]

    # The evidence, as the app reads it, in the same order with the same flags.
    read = await app.get(f"{BASE}/spec/evidence/ev-te", headers=auth_headers)
    assert read.status_code == 200, read.text
    assert [(r["id"], r["flagged"]) for r in read.json()["probe"]["results"]] == [
        ("ff_passed", True),
        ("ff_errored", True),
        ("ff_not_run", True),
        ("g_failed", True),
        ("g_errored", True),
        ("ff_failed", False),
        ("g_passed", False),
    ]


async def test_flags_lead_across_pieces_and_a_piece_not_probed_says_why(app):
    """Flagged tests of every piece come before any unflagged one; a piece not probed reads its
    reason and detail; evidence of another kind is not test evidence and is not listed."""
    await _task()
    await _evidence("ev-1", [{"id": "t_ok", "expect": "fails_first"}], minutes=9)
    await _probe("ev-1", [{"id": "t_ok", "expect": "fails_first", "outcome": "failed"}])
    await _evidence("ev-2", [{"id": "t_bad", "expect": "fails_first"}], minutes=8)
    await _probe("ev-2", [{"id": "t_bad", "expect": "fails_first", "outcome": "passed"}])
    await _evidence("ev-3", [{"id": "t_slow", "expect": "fails_first"}], minutes=7)
    await _probe(
        "ev-3",
        [],
        state="not_probed",
        reason="did_not_finish",
        detail="the check's time limit (120 s)",
    )
    await _evidence("ev-4", None, minutes=6)
    await _evidence("ev-5", None, kind="manual_observation", minutes=5)

    probe = _section(await _sections(), briefing_test_edits.PROBE_HEADING)
    assert probe == [
        "- FLAGGED t_bad (fails_first): passed on the old code (FR-1, `ev-2`)",
        "- t_ok (fails_first): failed (FR-1, `ev-1`)",
        "- not probed: did_not_finish — the check's time limit (120 s) (FR-1, `ev-3`)",
        "- not probed: no_tests — the evidence names no tests (FR-1, `ev-4`)",
    ]


# --- FR-9: deleted and skipped, from the reports -------------------------------------------------


async def test_deleted_and_skip_added_are_read_from_the_reports_over_files_both_covered(app):
    """deleted-and-skip-from-reports: t2 deleted or renamed, t1 skip added, t3 (a file the task's
    run did not cover) not listed; every `file` empty, as pytest's report gives it."""
    await _task(checks=[CHECK])
    await _history(
        "main-run-1",
        "main",
        [
            ("tests/test_a.py::t1", "passed"),
            ("tests/test_a.py::t2", "passed"),
            ("tests/test_b.py::t3", "passed"),
        ],
        commit_sha="a" * 40,
    )
    await _task_check_run("tcr-1")
    await _history("tcr-1", "review", [("tests/test_a.py::t1", "skipped")])

    edits = _section(await _sections(), briefing_test_edits.EDITS_HEADING)
    assert edits == [
        "- deleted or renamed: tests/test_a.py::t2 (tests/test_a.py)",
        "- skip added: tests/test_a.py::t1 (tests/test_a.py)",
    ]


async def test_the_newest_runs_are_compared(app):
    """Main's newest run and the task's newest review run are the ones read: an older main run
    naming a test since removed from main does not list it deleted."""
    await _task(checks=[CHECK])
    await _history(
        "main-old", "main", [("tests/test_a.py::gone", "passed"), ("tests/test_a.py::t1", "passed")]
    )
    await _history("main-new", "main", [("tests/test_a.py::t1", "passed")])
    await _task_check_run("tcr-old")
    await _history("tcr-old", "review", [("tests/test_a.py::t1", "skipped")])
    await _task_check_run("tcr-new")
    await _history("tcr-new", "review", [("tests/test_a.py::t1", "passed")])

    edits = _section(await _sections(), briefing_test_edits.EDITS_HEADING)
    assert edits == [briefing_test_edits.NOTHING_WEAKENED]


# --- FR-10: removed test lines, capped -----------------------------------------------------------


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


async def test_removed_test_lines_are_grouped_by_file_and_capped(app, tmp_path):
    """removed-lines-capped: two test files and one source file lose more than the limit in all;
    the test files' lines are grouped by file with hunks, the source file's are not listed, and
    the count left out is stated."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "tests").mkdir()
    (repo / "src").mkdir()
    (repo / "tests" / "test_a.py").write_text(
        "".join(f"    assert a{n}\n" for n in range(150)), encoding="utf-8"
    )
    (repo / "pkg_test.py").write_text(
        "".join(f"    assert b{n}\n" for n in range(100)), encoding="utf-8"
    )
    (repo / "src" / "app.py").write_text(
        "".join(f"x{n} = {n}\n" for n in range(30)), encoding="utf-8"
    )
    _commit_all(repo, "main's tests")
    _git(repo, "checkout", "-q", "-b", "work")
    (repo / "tests" / "test_a.py").write_text("    assert a0\n", encoding="utf-8")
    (repo / "pkg_test.py").write_text("", encoding="utf-8")
    (repo / "src" / "app.py").write_text("x0 = 0\n", encoding="utf-8")
    tip = _commit_all(repo, "weaken")

    await _task(checks=[CHECK])
    edits = _section(await _sections(repo=repo, tip=tip), briefing_test_edits.EDITS_HEADING)

    # No per-test report to compare with, said, and the diff listed all the same.
    assert edits[0] == briefing_test_edits.NO_REPORT
    assert "- lines removed from `pkg_test.py`:" in edits
    assert "- lines removed from `tests/test_a.py`:" in edits
    assert not any("app.py" in line or line.startswith("-x") for line in edits)
    removed = [line for line in edits if line.startswith("-    assert")]
    assert len(removed) == briefing_test_edits.REMOVED_LINES_LIMIT
    # 149 + 100 removed from tests, 200 shown.
    assert edits[-1] == "(49 more removed lines not shown)"
    hunks = [line for line in edits if line.startswith("@@")]
    assert hunks and all(line.startswith("@@ -") for line in hunks)
    assert edits.count("```diff") == 2


def test_removed_lines_reads_only_test_files_and_a_line_that_looks_like_a_header():
    """A removed line `-- x` shows as `--- x` inside a hunk: it is a removed line, not a header."""
    diff = "\n".join(
        [
            "diff --git a/tests/test_x.py b/tests/test_x.py",
            "index 1..2 100644",
            "--- a/tests/test_x.py",
            "+++ b/tests/test_x.py",
            "@@ -3,2 +3,0 @@ def test_x():",
            "--- x",
            "-    assert y",
            "diff --git a/lib/x.py b/lib/x.py",
            "--- a/lib/x.py",
            "+++ b/lib/x.py",
            "@@ -1 +0,0 @@",
            "-gone = 1",
        ]
    )
    found = briefing_test_edits.removed_lines(diff, ["tests/**"])
    assert found.files == [
        ("tests/test_x.py", [["@@ -3,2 +3,0 @@ def test_x():", "--- x", "-    assert y"]])
    ]
    assert found.left_out == 0


# --- FR-11: the absence says why -----------------------------------------------------------------


async def test_a_change_touching_no_tests_says_nothing_was_weakened(app, tmp_path):
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "work")
    (repo / "f.py").write_text("def f():\n    return 2\n", encoding="utf-8")
    tip = _commit_all(repo, "change f")
    await _task(checks=[CHECK])
    await _history("main-run", "main", [("tests/test_a.py::t1", "passed")])
    await _task_check_run("tcr-1")
    await _history("tcr-1", "review", [("tests/test_a.py::t1", "passed")])

    edits = _section(await _sections(repo=repo, tip=tip), briefing_test_edits.EDITS_HEADING)
    assert edits == ["No test was deleted, skipped or had lines removed."]


async def test_a_project_with_no_per_test_report_says_so(app):
    """A check with no report (and so no re-run of named tests) is no per-test report."""
    await _task(checks=[{"name": "lint", "command": "ruff check ."}])
    edits = _section(await _sections(), briefing_test_edits.EDITS_HEADING)
    assert edits == ["Not compared: no per-test report."]


async def test_a_project_whose_main_has_no_check_run_says_so(app):
    await _task(checks=[CHECK])
    await _task_check_run("tcr-1")
    await _history("tcr-1", "review", [("tests/test_a.py::t1", "passed")])
    edits = _section(await _sections(), briefing_test_edits.EDITS_HEADING)
    assert edits == ["Not compared: no check run on main yet."]


def test_the_check_is_the_first_in_the_operators_order_with_a_report_and_rerun():
    """D6, in `Project.checks` order even where a fast check sorts first for running."""
    fast = {**CHECK, "name": "fast-tests", "fast": True}
    project = Project(id="p", name="p", checks=[CHECK, fast, {"name": "x", "command": "y"}])
    assert briefing_test_edits.probe_check(project)["name"] == "pytest"
    no_placeholder = {**CHECK, "rerun_command": "pytest --lf"}
    assert (
        briefing_test_edits.probe_check(Project(id="p", name="p", checks=[no_placeholder])) is None
    )
    landing_only = {**CHECK, "phase": "landing"}
    assert briefing_test_edits.probe_check(Project(id="p", name="p", checks=[landing_only])) is None


# --- the review turn's context carries both sections ---------------------------------------------


async def test_a_review_turn_context_carries_both_sections_after_the_review_lines(
    app, auth_headers, bind_runner, bind_project_workspace, tmp_path, monkeypatch
):
    repo = _init_repo(tmp_path / "repo")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ledger.py").write_text(
        "def test_it():\n    assert balance() == 0\n", encoding="utf-8"
    )
    _commit_all(repo, "a test on main")
    sha = _author_commit(repo, filename="tests/test_ledger.py", body="def test_it():\n    pass\n")
    await bind_project_workspace(repo)
    monkeypatch.setattr(worktrees, "ensure_review_checkout", _REAL_ENSURE_REVIEW_CHECKOUT)
    # A peer and a spec binding, so the profile carries its Team and specification subsections.
    await _roster(app, auth_headers, bind_runner, "critic", "builder")
    await _reviewable_task(commit=sha, reviewer_declaration="")
    async with async_session_factory() as session:
        (await session.get(Project, "proj-test")).main_branch = "main"
        await session.commit()

    fake_spawn = _fake_pty(['{"type":"result","subtype":"success","is_error":false}\n'])
    with patch("hub.api.v1.agent_trigger.PtySession.spawn", fake_spawn):  # noqa: SIM117
        with patch("hub.runner_adapters.base.shutil.which", return_value="/usr/bin/claude"):
            response = await _trigger_review(app, auth_headers)
            assert response.status_code == 200, response.text
            await _await_background_run()

    cwd = Path(fake_spawn.call_args.kwargs["cwd"])
    context = (cwd / ".agentweave" / "context" / "critic.md").read_text(encoding="utf-8")
    lines = context.splitlines()
    probe_at = lines.index("## Test evidence on the old code")
    edits_at = lines.index("## Test edits")
    assert (
        lines.index(
            "- **This is a review turn. You are reviewing someone else's work, not doing your own.**"
        )
        < probe_at
        < edits_at
    )
    # The task's one piece is a commit, not test evidence; the project has no checks.
    assert "No test evidence awaits your decision on this task." in lines[probe_at:edits_at]
    edits = lines[edits_at:]
    assert "Not compared: no per-test report." in edits
    assert "- lines removed from `tests/test_ledger.py`:" in edits
    assert "-    assert balance() == 0" in edits
    # ESFWC-9: both are `##` sections of their own, after every `###` subsection of the Project
    # Operating Profile. Appended inside the workspace list, they took the rest of it and the spec
    # binding, Team and verdict rules under `## Test edits`.
    profile_at = lines.index("## Project Operating Profile")
    profile_subsections = [line for line in lines[profile_at:probe_at] if line.startswith("### ")]
    for heading in (
        "### Your workspace",
        "### The specification this task implements",
        "### Team",
        "### Evidence is decided by verdicts",
    ):
        assert heading in profile_subsections, heading
    assert not any(
        line.startswith("# ") or line.startswith("## ") for line in lines[profile_at + 1 : probe_at]
    )
    end = next(
        (i for i in range(edits_at + 1, len(lines)) if lines[i].startswith(("# ", "## "))),
        len(lines),
    )
    assert not any(line.startswith("### ") for line in lines[probe_at:end])
    assert lines[end].startswith("## Precedence")
    assert not any(line.startswith("- Resolve every path") for line in lines[edits_at:])
