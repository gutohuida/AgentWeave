"""The reviewer's two Hub-written sections about a task's tests (`evidence-is-shown-to-fail-without-
the-change-and-test-edits-are-visible`, FR-6, FR-9, FR-10, FR-11, D9, the Contract).

**`## Test evidence on the old code`** (FR-6) is what the fails-on-base probe found for each piece of
test evidence the task's reviewer decides: every probed test with its mark and outcome, those whose
outcome contradicts the mark (`requirement_evidence.flagged`) first, then each piece not probed with
its reason. Running the probe is `evidence_probe`'s; this only reads its rows.

**`## Test edits`** (FR-9, FR-10, FR-11) is what the change did to the tests, read without knowing the
language: the task's newest `review`-phase run of the probe's check (D6) against the newest
`main`-phase run of the same check in `test_history`, over the files both runs covered, for tests
deleted (or renamed) and skips added; and `git diff <base> <tip>` over the project's test files
(`project_test_paths`) for the lines removed, at most `REMOVED_LINES_LIMIT`. Where there is nothing
to list it says which: nothing was weakened, or the comparison could not be made and why.

Both only inform the reviewer (FR-7). `briefing_lines` is the one entry, and never raises: a fault
here narrows the briefing, never stops the review.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import blocking, check_history, project_checks, project_test_paths, requirement_evidence
from .db.models import (
    CheckTestOutcome,
    Project,
    RequirementEvidence,
    SpecRequirement,
    Task,
    TaskCheckRun,
)
from .subprocess_windows import no_console_kwargs

logger = logging.getLogger(__name__)

PROBE_HEADING = "## Test evidence on the old code"
EDITS_HEADING = "## Test edits"

#: The most removed test-file lines the briefing lists (D9); the rest are counted.
REMOVED_LINES_LIMIT = 200

NOTHING_WEAKENED = "No test was deleted, skipped or had lines removed."
NO_REPORT = "Not compared: no per-test report."
NO_MAIN_RUN = "Not compared: no check run on main yet."

#: The evidence kind the probe reads (the Contract: test evidence).
TEST_EVIDENCE_KIND = "test_result"


# --- which check -----------------------------------------------------------------------------------


def probe_check(project: Optional[Project]) -> Optional[Dict[str, Any]]:
    """D6: the first of *project*'s checks, in `Project.checks` order, that runs before review and
    has a JUnit `report_path` and a `rerun_command` containing `{tests}`; `None` where none does.
    The probe runs through it, and the test-edit list reads its history."""
    checks = project_checks.configured_checks(project, project_checks.PHASE_REVIEW)
    by_name = {check["name"]: check for check in checks}
    for raw in (project.checks or []) if project is not None else []:
        check = by_name.get(str(raw.get("name"))) if isinstance(raw, dict) else None
        if (
            check is not None
            and check.get("report_path")
            and "{tests}" in str(check.get("rerun_command") or "")
        ):
            return check
    return None


# --- the probe's section ---------------------------------------------------------------------------


async def probe_lines(session: AsyncSession, task: Task) -> List[str]:
    """`## Test evidence on the old code` for *task*: its awaiting test evidence, each named test
    as `- FLAGGED <id> (<expect>): <outcome> on the old code` (flagged, all of them first) or
    `- <id> (<expect>): <outcome>`, then each piece not probed as `- not probed: <reason> —
    <detail>`."""
    rows = (
        (
            await session.execute(
                select(RequirementEvidence, SpecRequirement.identifier)
                .join(SpecRequirement, SpecRequirement.id == RequirementEvidence.requirement_id)
                .where(
                    RequirementEvidence.task_id == task.id,
                    RequirementEvidence.review_state == requirement_evidence.AWAITING,
                )
                .order_by(RequirementEvidence.produced_at, RequirementEvidence.id)
            )
        )
        .tuples()
        .all()
    )
    pieces = [
        (evidence, identifier)
        for evidence, identifier in rows
        if evidence.kind == TEST_EVIDENCE_KIND or evidence.tests
    ]
    lines = [PROBE_HEADING, ""]
    if not pieces:
        lines.extend(["No test evidence awaits your decision on this task.", ""])
        return lines
    probes = await requirement_evidence.newest_probes(session, [e.id for e, _ in pieces])
    flagged: List[str] = []
    shown: List[str] = []
    not_probed: List[str] = []
    for evidence, identifier in pieces:
        view = requirement_evidence.probe_view(evidence, probes.get(evidence.id))
        where = f"{identifier or 'evidence'}, `{evidence.id}`"
        if view["state"] == requirement_evidence.PROBE_PROBED:
            for result in view["results"]:
                if result["flagged"]:
                    flagged.append(
                        f"- FLAGGED {result['id']} ({result['expect']}): {result['outcome']} on "
                        f"the old code ({where})"
                    )
                else:
                    shown.append(
                        f"- {result['id']} ({result['expect']}): {result['outcome']} ({where})"
                    )
        elif view["state"] == requirement_evidence.PROBE_RUNNING:
            not_probed.append(
                f"- not probed: running — the probe had not finished when this briefing was "
                f"written ({where})"
            )
        else:
            reason = view["reason"] or "not yet"
            detail = view["detail"] or "no reason was recorded"
            not_probed.append(f"- not probed: {reason} — {detail} ({where})")
    lines.extend([*flagged, *shown, *not_probed, ""])
    return lines


# --- the test-edit section -------------------------------------------------------------------------


def file_of(row: Tuple[str, str]) -> str:
    """D9: a test's file is the report's `file` for it, else its id up to the first `::`
    (pytest's xunit2 report gives an empty `file`)."""
    test_id, file = row
    return file or test_id.split("::", 1)[0]


@dataclass
class Comparison:
    """What the two reports say the change did: tests gone from a file both runs covered, and tests
    that ran on main and are skipped in the task's run, each `(id, file)` in main's order."""

    deleted: List[Tuple[str, str]] = field(default_factory=list)
    skip_added: List[Tuple[str, str]] = field(default_factory=list)


def compare(
    main_rows: Sequence[Tuple[str, str, str]], task_rows: Sequence[Tuple[str, str, str]]
) -> Comparison:
    """FR-9 over two runs' `(test id, file, outcome)` rows, each in the order recorded."""
    task_outcomes = {test: outcome for test, _, outcome in task_rows}
    task_files = {file_of((test, file)) for test, file, _ in task_rows}
    main_files = {file_of((test, file)) for test, file, _ in main_rows}
    both = task_files & main_files
    found = Comparison()
    seen: set = set()
    for test, file, outcome in main_rows:
        path = file_of((test, file))
        if test in seen or path not in both:
            continue
        seen.add(test)
        if test not in task_outcomes:
            found.deleted.append((test, path))
        elif outcome != check_history.SKIPPED and task_outcomes[test] == check_history.SKIPPED:
            found.skip_added.append((test, path))
    return found


async def _run_rows(
    session: AsyncSession, project_id: str, check_run_id: str
) -> List[Tuple[str, str, str]]:
    rows = (
        await session.execute(
            select(CheckTestOutcome.test_id, CheckTestOutcome.file, CheckTestOutcome.outcome)
            .where(
                CheckTestOutcome.project_id == project_id,
                CheckTestOutcome.check_run_id == check_run_id,
            )
            .order_by(CheckTestOutcome.id)
        )
    ).all()
    return [(test, file or "", outcome) for test, file, outcome in rows]


async def _task_run(session: AsyncSession, task: Task, check_name: str) -> Optional[str]:
    """The task's newest `review`-phase check run that recorded *check_name*'s report."""
    return (
        await session.execute(
            select(CheckTestOutcome.check_run_id)
            .where(
                CheckTestOutcome.project_id == task.project_id,
                CheckTestOutcome.check_name == check_name,
                CheckTestOutcome.phase == check_history.PHASE_REVIEW,
                CheckTestOutcome.check_run_id.in_(
                    select(TaskCheckRun.id).where(TaskCheckRun.task_id == task.id)
                ),
            )
            .order_by(CheckTestOutcome.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _main_run(
    session: AsyncSession, project_id: str, check_name: str
) -> Optional[Tuple[str, Optional[str]]]:
    """Main's newest `main`-phase run of *check_name*: (run id, commit)."""
    row = (
        await session.execute(
            select(CheckTestOutcome.check_run_id, CheckTestOutcome.commit_sha)
            .where(
                CheckTestOutcome.project_id == project_id,
                CheckTestOutcome.check_name == check_name,
                CheckTestOutcome.phase == check_history.PHASE_MAIN,
            )
            .order_by(CheckTestOutcome.id.desc())
            .limit(1)
        )
    ).first()
    return (row[0], row[1]) if row is not None else None


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "core.quotepath=off", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        **no_console_kwargs(),
    )


def merge_base(repo: Path, tip: str, main_branch: Optional[str]) -> Optional[str]:
    """`git merge-base <tip> <main>`, the line of work's base (D7); `None` where there is none."""
    if not main_branch:
        return None
    result = _git(repo, "merge-base", tip, main_branch)
    base = result.stdout.strip() if result.returncode == 0 else ""
    return base or None


def is_older(repo: Path, main_sha: str, base: str) -> bool:
    """Whether *main_sha* is a strict ancestor of *base*: main's run predates the task's base."""
    if main_sha == base:
        return False
    return _git(repo, "merge-base", "--is-ancestor", main_sha, base).returncode == 0


@dataclass
class Removed:
    """FR-10: removed test-file lines, each file's hunks as `[header, line, ...]`, and how many
    removed lines were left out beyond the limit."""

    files: List[Tuple[str, List[List[str]]]] = field(default_factory=list)
    left_out: int = 0

    @property
    def empty(self) -> bool:
        return not self.files and not self.left_out


def removed_lines(diff: str, patterns: Sequence[str], limit: int = REMOVED_LINES_LIMIT) -> Removed:
    """The lines *diff* (`git diff -U0`) removes from test files by *patterns*, grouped by file
    with their hunk headers, at most *limit* of them; the rest counted in `left_out`."""
    found = Removed()
    shown = 0
    in_header = False
    path: Optional[str] = None
    hunks: Optional[List[List[str]]] = None
    hunk: Optional[List[str]] = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_header, path, hunks, hunk = True, None, None, None
            continue
        if line.startswith("@@"):
            in_header = False
            hunk = [line]
            continue
        if in_header:
            # The file's old path: a removed line belongs to it (`/dev/null` for an added file).
            if line.startswith("--- "):
                old = line[4:]
                path = old[2:] if old.startswith("a/") else None
                if path is not None and not project_test_paths.is_test_file(path, patterns):
                    path = None
            continue
        if path is None or hunk is None or not line.startswith("-"):
            continue
        if shown >= limit:
            found.left_out += 1
            continue
        if hunks is None:
            hunks = []
            found.files.append((path, hunks))
        if not hunks or hunks[-1] is not hunk:
            hunks.append(hunk)
        hunk.append(line)
        shown += 1
    return found


def _diff(repo: Path, base: str, tip: str) -> Optional[str]:
    result = _git(repo, "diff", "--no-color", "--no-ext-diff", "-M", "-U0", base, tip)
    return result.stdout if result.returncode == 0 else None


async def edit_lines(
    session: AsyncSession,
    task: Task,
    *,
    repo: Optional[Path],
    tip: Optional[str],
) -> List[str]:
    """`## Test edits` for *task* at *tip*, its diff read in *repo* (any checkout of the project's
    repository)."""
    project = await session.get(Project, task.project_id)
    lines = [EDITS_HEADING, ""]
    base = None
    removed = Removed()
    if repo is not None and tip:
        base = await blocking.run(merge_base, repo, tip, project.main_branch if project else None)
        if base is not None and base != tip:
            diff = await blocking.run(_diff, repo, base, tip)
            if diff:
                removed = removed_lines(diff, project_test_paths.patterns_of(project))

    check = probe_check(project)
    absence: Optional[str] = None
    found = Comparison()
    stale: Optional[str] = None
    task_run = await _task_run(session, task, check["name"]) if check is not None else None
    main_run = (
        await _main_run(session, task.project_id, check["name"]) if task_run is not None else None
    )
    if check is None or task_run is None:
        absence = NO_REPORT
    elif main_run is None:
        absence = NO_MAIN_RUN
    else:
        main_id, main_sha = main_run
        found = compare(
            await _run_rows(session, task.project_id, main_id),
            await _run_rows(session, task.project_id, task_run),
        )
        if (
            main_sha
            and base
            and repo is not None
            and await blocking.run(is_older, repo, main_sha, base)
        ):
            stale = (
                f"Main's newest check run is on `{main_sha[:12]}`, older than where this task "
                f"left main (`{base[:12]}`): a test added on main since may be missing from it."
            )

    if absence is None and not found.deleted and not found.skip_added and removed.empty:
        lines.extend([NOTHING_WEAKENED, ""])
        return lines
    if absence is not None:
        lines.append(absence)
    if stale is not None:
        lines.append(stale)
    lines.extend(f"- deleted or renamed: {test} ({path})" for test, path in found.deleted)
    lines.extend(f"- skip added: {test} ({path})" for test, path in found.skip_added)
    for path, hunks in removed.files:
        lines.append(f"- lines removed from `{path}`:")
        lines.append("```diff")
        for hunk in hunks:
            lines.extend(hunk)
        lines.append("```")
    if removed.left_out:
        lines.append(f"({removed.left_out} more removed lines not shown)")
    lines.append("")
    return lines


async def briefing_lines(
    session: AsyncSession, task: Optional[Task], *, repo: Optional[Path], tip: Optional[str]
) -> List[str]:
    """Both sections, in the Contract's order, for the reviewer of *task* at commit *tip*. Never
    raises: a fault leaves the sections out and is logged."""
    if task is None:
        return []
    try:
        return [
            *await probe_lines(session, task),
            *await edit_lines(session, task, repo=repo, tip=tip),
        ]
    except Exception:  # noqa: BLE001 -- the briefing narrows; the review still happens
        logger.warning("could not compose the test sections for task %s", task.id, exc_info=True)
        return []
