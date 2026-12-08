"""The fails-on-base probe (`evidence-is-shown-to-fail-without-the-change-and-test-edits-are-
visible`, FR-2 to FR-5, FR-7, FR-12, D5-D7).

At a hand-in, each piece of the task's awaiting evidence that names tests (`RequirementEvidence.
tests`) is probed once for the task's tip: the named tests run on the code at the point the task's
line of work left main (`git merge-base <tip> <main>`, D7), with the branch's test files -- by the
project's test-path patterns (`project_test_paths`) -- laid over it, in a scratch checkout of the
probe's own (`.agentweave/checks/probe-<task_id>`), never the task's check checkout. One
`evidence_probes` row per piece per hand-in says what each test did there: failed at its
assertion, errored before reaching one, passed on base, or was not run.

**Nothing an agent wrote is executed** (FR-3, `project_checks`' own rule): the probe runs only the
project's first check, in `Project.checks` order, whose `rerun_command` takes `{tests}` and that
writes a JUnit report (D6), with the named ids substituted through `project_checks.rerun_check`.
The evidence's own `command` is never read here.

The probe holds one check slot, as any check run does (D5), and its tree is never the task's, so
no passing result is reused for it. While a row is `running` the task's review waits for it as it
waits for its checks (`review_wait`, FR-12); every ending -- probed, a Hub fault, the check's time
limit, a Hub restart (`end_leftover_probes`) -- releases it, and asks for the review it held.

The probe only informs (FR-7): nothing reads its outcome to refuse a hand-in, an evidence decision,
a review or an approval.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from . import project_checks, project_test_paths
from .db.engine import async_session_factory
from .db.models import EvidenceProbe, Project, RequirementEvidence, Task
from .requirement_evidence import (
    DID_NOT_FINISH,
    ID_NOT_PASSABLE,
    NO_RERUN_CHECK,
    OUTCOME_ERRORED,
    OUTCOME_FAILED,
    OUTCOME_NOT_RUN,
    OUTCOME_PASSED,
    PROBE_NOT_PROBED,
    PROBE_PROBED,
    PROBE_RUNNING,
    flagged,
)
from .utils import short_id

logger = logging.getLogger(__name__)

#: The review gate's reason while a probe runs (the Contract's review gate).
RUNNING_REASON = "the fails-on-base probe is running"
#: What a piece's detail says for each way a probe does not finish (FR-5). Each starts with the
#: words the reviewer reads in brackets: "probe did not finish (time limit)".
TIME_LIMIT = "time limit"
HUB_FAULT = "Hub fault"
HUB_RESTARTED = "Hub restarted"
#: Task states a probe is never started for: the work is decided.
_DECIDED_TASK = ("approved", "rejected")
#: Where the probe's own checkout lives, beside the task's (`project_checks._checkout_path`).
_CHECKOUT_PREFIX = "probe-"
#: One probe at a time per task: two hand-ins in quick succession share the task's checkout path.
#: Keyed by event loop too, as `project_checks`' slots are: a lock belongs to one loop.
_task_locks: Dict[Tuple[int, str], asyncio.Lock] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- which check, and what it can be asked ------------------------------------------------------


def probe_check(project: Optional[Project]) -> Optional[Dict[str, Any]]:
    """The check the probe runs (D6): the first, in `Project.checks` order, of the checks a task's
    pre-review run executes whose `rerun_command` takes `{tests}` and that writes a JUnit report;
    `None` where none does. `configured_checks` puts fast checks first, so the operator's order is
    read from the raw list."""
    usable = {
        check["name"]: check
        for check in project_checks.configured_checks(project, project_checks.PHASE_REVIEW)
        if check.get("report_path")
        and project_checks.TESTS_PLACEHOLDER in str(check.get("rerun_command") or "")
    }
    for raw in (project.checks if project is not None else None) or []:
        name = str(raw.get("name") or "") if isinstance(raw, dict) else ""
        if name in usable:
            return usable[name]
    return None


def unpassable(check: Dict[str, Any], tests: Sequence[str]) -> Optional[str]:
    """Why *tests* cannot be handed to *check*'s re-run command, or `None` where they can: an id
    the check's shell cannot carry as itself (a double quote or `%` on Windows, a newline), or a
    command past `MAX_RERUN_COMMAND_CHARS`."""
    from .project_checks import _shell_argument

    for test in tests:
        if _shell_argument(test) is None:
            return (
                f"test id {test!r} cannot be passed to check {check['name']}'s re-run command "
                "as one argument on this machine's shell"
            )
    if project_checks.rerun_command(check, tests) is None:
        return (
            f"the {len(tests)} named test ids make check {check['name']}'s re-run command longer "
            f"than {project_checks.MAX_RERUN_COMMAND_CHARS} characters"
        )
    return None


# --- the tree: old code, the branch's tests -----------------------------------------------------


def _git_out(root: Path, *args: str) -> Optional[str]:
    done = project_checks._git(root, *args)
    return done.stdout if done.returncode == 0 else None


def merge_base(root: Path, tip: str, main_branch: str) -> Optional[str]:
    """Where *tip*'s line of work left main (D7): their merge base, or `None` where there is none."""
    found = _git_out(root, "merge-base", tip, f"refs/heads/{main_branch}")
    return found.strip() or None if found else None


def _files_at(root: Path, commit: str) -> List[str]:
    listed = _git_out(root, "ls-tree", "-r", "-z", "--name-only", commit)
    if listed is None:
        raise RuntimeError(f"could not list the files at {commit[:12]}")
    return [path for path in listed.split("\0") if path]


def checkout_path(root: Path, task_id: str) -> Path:
    """The probe's own scratch checkout for *task_id*: never the task's check checkout."""
    return project_checks._checkout_path(root, f"{_CHECKOUT_PREFIX}{task_id}")


def build_tree(
    root: Path, task_id: str, base: str, tip: str, patterns: Sequence[str]
) -> Tuple[Path, List[str]]:
    """A detached checkout at *base* with *tip*'s test files (by *patterns*) laid over it, and the
    test files the branch deleted or renamed away removed (D7, D8). Returns the checkout and the
    test files laid over. Raises where git cannot build it."""
    path = project_checks._checkout(root, f"{_CHECKOUT_PREFIX}{task_id}", base)
    at_tip = _files_at(root, tip)
    tests = project_test_paths.among(at_tip, patterns)
    kept = set(at_tip)
    for gone in project_test_paths.among(_files_at(root, base), patterns):
        if gone not in kept:
            (path / gone).unlink(missing_ok=True)
    if tests:
        listing = path.parent / f"{path.name}.paths"
        listing.write_bytes(b"\0".join(test.encode("utf-8") for test in tests) + b"\0")
        try:
            laid = project_checks._git(
                path,
                "--literal-pathspecs",
                "checkout",
                tip,
                f"--pathspec-from-file={listing}",
                "--pathspec-file-nul",
                timeout=project_checks.CHECKOUT_TIMEOUT_SECONDS,
            )
        finally:
            listing.unlink(missing_ok=True)
        if laid.returncode != 0:
            raise RuntimeError(
                f"could not lay the branch's tests over: {laid.stderr.strip()[:300]}"
            )
    return path, tests


# --- outcomes -----------------------------------------------------------------------------------


def outcome_of(report: project_checks.TestReport, test: str) -> str:
    """*test*'s one outcome by *report* (FR-4): its `<failure>` is failed at its assertion, its
    `<error>` errored before reaching one, a pass passed on base, and a test the report does not
    name -- or names skipped, so it did not run -- not run."""
    if test not in report.outcomes or report.outcomes[test] is None:
        return OUTCOME_NOT_RUN
    if report.outcomes[test]:
        return OUTCOME_ERRORED if test in report.errors else OUTCOME_FAILED
    return OUTCOME_PASSED


def results_of(
    report: project_checks.TestReport, tests: Sequence[Dict[str, str]]
) -> List[Dict[str, Any]]:
    """Each named test with its mark, outcome and whether it is flagged, in the order recorded."""
    results = []
    for item in tests:
        outcome = outcome_of(report, item["id"])
        results.append(
            {
                "id": item["id"],
                "expect": item["expect"],
                "outcome": outcome,
                "flagged": flagged(item["expect"], outcome),
            }
        )
    return results


#: What one piece's probe found: its state, reason, detail and results.
Found = Tuple[str, Optional[str], Optional[str], Optional[List[Dict[str, Any]]]]


def probe_one(check: Dict[str, Any], cwd: Path, tests: Sequence[Dict[str, str]]) -> Found:
    """Run *tests* through *check*'s re-run command in *cwd* and read its report (blocking)."""
    ids = [item["id"] for item in tests]
    asked = project_checks.rerun_check(check, ids)
    if asked is None:  # `start` asked `unpassable` first; read defensively
        return PROBE_NOT_PROBED, ID_NOT_PASSABLE, unpassable(check, ids), None
    ran = project_checks.run_one(asked, cwd)
    if ran.get("timed_out"):
        return (
            PROBE_NOT_PROBED,
            DID_NOT_FINISH,
            f"{TIME_LIMIT}: check {check['name']}'s re-run ran past its "
            f"{check['timeout_seconds']}s time limit",
            None,
        )
    report, how = project_checks.read_report(asked, cwd)
    if report is None:
        said = (ran.get("output_tail") or "").strip()[-300:]
        return (
            PROBE_NOT_PROBED,
            DID_NOT_FINISH,
            f"{HUB_FAULT}: check {check['name']}'s re-run left no JUnit report to read ({how}, "
            f"exit {ran.get('exit_code')})" + (f": {said}" if said else ""),
            None,
        )
    return PROBE_PROBED, None, None, results_of(report, tests)


# --- the hand-in --------------------------------------------------------------------------------


async def start(project_id: str, task_id: str) -> List[str]:
    """Start *task_id*'s probe for its current tip: a row for each piece of its awaiting evidence
    that names tests and has none for this tip yet, `running` where it will run, else ended at once
    `not_probed` with its reason (FR-5). The ids of the rows written. Never raises: a probe that
    cannot start holds no review."""
    try:
        return await _start(project_id, task_id)
    except Exception:  # noqa: BLE001 -- the checks and the review go on without it
        logger.warning("could not start the fails-on-base probe of %s", task_id, exc_info=True)
        return []


async def _start(project_id: str, task_id: str) -> List[str]:
    from .project_workspace import ProjectWorkspaceError, resolve_project_workspace
    from .task_integration import task_branch_tip

    async with async_session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None or task.project_id != project_id or task.status in _DECIDED_TASK:
            return []
        pieces = [
            piece
            for piece in (
                await session.execute(
                    select(RequirementEvidence)
                    .where(RequirementEvidence.task_id == task_id)
                    .where(RequirementEvidence.review_state == "awaiting")
                    .order_by(RequirementEvidence.produced_at, RequirementEvidence.id)
                )
            ).scalars()
            if piece.tests
        ]
        if not pieces:
            return []
        project = await session.get(Project, project_id)
        if project is None or not project.main_branch:
            return []
        try:
            root = (await resolve_project_workspace(session, project_id)).root
        except ProjectWorkspaceError:
            return []
        tip = await asyncio.to_thread(task_branch_tip, root, task_id)
        if not tip:
            return []
        probed = set(
            (
                await session.execute(
                    select(EvidenceProbe.evidence_id)
                    .where(EvidenceProbe.task_id == task_id)
                    .where(EvidenceProbe.tip_commit == tip)
                )
            ).scalars()
        )
        pieces = [piece for piece in pieces if piece.id not in probed]
        if not pieces:
            return []
        check = probe_check(project)
        base = await asyncio.to_thread(merge_base, root, tip, project.main_branch)
        patterns = project_test_paths.patterns_of(project)
        now = _now()
        rows: List[EvidenceProbe] = []
        to_run: List[Tuple[str, List[Dict[str, str]]]] = []
        for piece in pieces:
            tests = [dict(item) for item in piece.tests]
            row = EvidenceProbe(
                id=f"prb-{short_id()}",
                project_id=project_id,
                task_id=task_id,
                evidence_id=piece.id,
                tip_commit=tip,
                base_commit=base,
                check_name=check["name"] if check is not None else None,
                state=PROBE_RUNNING,
                started_at=now,
            )
            ended = _cannot_run(check, base, project.main_branch, [t["id"] for t in tests])
            if ended is not None:
                row.state, row.reason, row.detail = PROBE_NOT_PROBED, ended[0], ended[1]
                row.ended_at = now
            else:
                to_run.append((row.id, tests))
            rows.append(row)
            session.add(row)
        await session.commit()
    if to_run and check is not None and base is not None:
        project_checks._background(
            _run(project_id, task_id, root, tip, base, check, patterns, to_run),
            f"run the fails-on-base probe of {task_id}",
        )
    return [row.id for row in rows]


def _cannot_run(
    check: Optional[Dict[str, Any]], base: Optional[str], main_branch: str, ids: Sequence[str]
) -> Optional[Tuple[str, str]]:
    """Why a piece is not probed before anything runs, as (reason, detail); `None` where it runs."""
    if check is None:
        return (
            NO_RERUN_CHECK,
            "no re-run command reporting per-test results: the project has no check whose "
            "re-run command takes {tests} and that writes a JUnit report",
        )
    why = unpassable(check, ids)
    if why is not None:
        return ID_NOT_PASSABLE, why
    if base is None:
        return (
            DID_NOT_FINISH,
            f"{HUB_FAULT}: the task's tip has no merge base with {main_branch}",
        )
    return None


async def _run(
    project_id: str,
    task_id: str,
    root: Path,
    tip: str,
    base: str,
    check: Dict[str, Any],
    patterns: Sequence[str],
    pieces: Sequence[Tuple[str, List[Dict[str, str]]]],
) -> None:
    """Probe each of *pieces* (row id, tests) in one check slot and one checkout. Every row this
    leaves `running` -- a fault, a cancellation -- is ended `did_not_finish` in the `finally`, and
    the review is released (D5)."""
    fault = "the probe ended without recording its outcome"
    lock = _task_locks.setdefault((id(asyncio.get_running_loop()), task_id), asyncio.Lock())
    try:
        async with lock, project_checks.check_slot():
            path, _ = await asyncio.to_thread(build_tree, root, task_id, base, tip, patterns)
            try:
                for row_id, tests in pieces:
                    state, reason, detail, results = await asyncio.to_thread(
                        probe_one, check, path, tests
                    )
                    await _end(row_id, state=state, reason=reason, detail=detail, results=results)
            finally:
                await asyncio.to_thread(project_checks._remove_checkout, root, path)
    except asyncio.CancelledError:
        fault = "the probe was stopped"
        raise
    except Exception as exc:  # noqa: BLE001 -- recorded on the rows below; the review goes on
        logger.warning("the fails-on-base probe of %s failed", task_id, exc_info=True)
        fault = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        try:
            for row_id, _ in pieces:
                await _end(
                    row_id,
                    state=PROBE_NOT_PROBED,
                    reason=DID_NOT_FINISH,
                    detail=f"{HUB_FAULT}: {fault}",
                    results=None,
                )
            await release(project_id, task_id)
        except Exception:  # noqa: BLE001 -- the restart's reconcile ends what is left
            logger.warning("could not end the fails-on-base probe of %s", task_id, exc_info=True)


async def _end(
    row_id: str,
    *,
    state: str,
    reason: Optional[str],
    detail: Optional[str],
    results: Optional[List[Dict[str, Any]]],
) -> None:
    """End *row_id* where it is still running; an ended row is left as it is."""
    async with async_session_factory() as session:
        row = await session.get(EvidenceProbe, row_id)
        if row is None or row.state != PROBE_RUNNING:
            return
        row.state, row.reason, row.detail, row.results = state, reason, detail, results
        row.ended_at = _now()
        await session.commit()


async def release(project_id: str, task_id: str) -> None:
    """The probe of *task_id* ended: once nothing of it still runs, ask for the review it held --
    the flow's firing, and the reviewer of finished work no build reviews -- as a check run's
    decision does (`project_checks._after_decided`). Never raises."""
    from . import flow_advance, review_on_completion

    try:
        async with async_session_factory() as session:
            if await running(session, task_id):
                return
            task = await session.get(Task, task_id)
            if task is None or task.status != "completed":
                return
            loop_id = task.loop_id
        if loop_id:
            flow_advance.request(loop_id)
        await review_on_completion.staff_review(project_id, task_id)
    except Exception:  # noqa: BLE001 -- the firing's tick and the stall sweep still look
        logger.warning("could not release the review the probe of %s held", task_id, exc_info=True)


# --- the review gate ----------------------------------------------------------------------------


async def running(session: AsyncSession, task_id: str) -> Optional[EvidenceProbe]:
    """A `running` probe row of *task_id*'s, or `None`."""
    return (
        (
            await session.execute(
                select(EvidenceProbe)
                .where(EvidenceProbe.task_id == task_id)
                .where(EvidenceProbe.state == PROBE_RUNNING)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


async def review_wait(session: AsyncSession, task: Task) -> Optional[project_checks.ReviewWait]:
    """The review of *task* waits while its hand-in's probe runs (FR-12): refused `checks_pending`
    by the transition, as an undecided check is. An ended probe of any outcome holds nothing."""
    if await running(session, task.id) is None:
        return None
    return project_checks.ReviewWait("running", None, RUNNING_REASON)


async def end_leftover_probes() -> int:
    """At startup: every probe a previous Hub left `running` is ended `did_not_finish` (D5), so no
    review stays held by a probe nothing runs. How many were ended."""
    async with async_session_factory() as session:
        result = await session.execute(
            update(EvidenceProbe)
            .where(EvidenceProbe.state == PROBE_RUNNING)
            .values(
                state=PROBE_NOT_PROBED,
                reason=DID_NOT_FINISH,
                detail=f"{HUB_RESTARTED}: the Hub stopped while the probe ran",
                ended_at=_now(),
            )
        )
        await session.commit()
        return int(result.rowcount or 0)
