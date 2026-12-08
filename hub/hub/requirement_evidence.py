"""Recording evidence, deciding it, and noticing when the ground moves under it.

An agent's assertion is not evidence. But that rule was originally aimed at the
wrong half: a stored test artifact is a **fact**, and it is the claim about what
it proves that needs judging. So producing evidence is open to anyone, and
**accepting** it is the controlled act.

Three rules follow, and each exists because of a specific way this goes wrong:

- **Agent-recorded evidence enters `awaiting`.** A run that reports "I verified
  it" produces a record awaiting review, never a verified requirement. A careful
  agent and a careless one report success in the same words with the same
  authority, and the record has to be able to tell them apart.
- **An agent may not accept evidence it produced.** Distinctness is on *agent*
  identity, not run identity — "a different run" is satisfied by an agent simply
  continuing its own work, which is how `task-lifecycle-governance` was first
  walked around in live use.
- **A project with no granted agent defers to the operator**, and that is a
  supported way to work rather than a degraded one. Someone may reasonably want
  to be the bottleneck.

Evidence is pinned to the requirement's digest at the moment it was produced.
That pin is the entire mechanism behind staleness: without it, a reworded
requirement keeps its old evidence looking current, and the difference is
unrecoverable after the fact.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from . import (
    blocking,
    git_facts,
    readable_ids,
    run_liveness,
    spec_index,
    traces,
    worktrees,
)
from .db.models import (
    Agent,
    EvidenceFootprint,
    EvidenceProbe,
    EvidenceReview,
    RequirementDrift,
    RequirementEvidence,
    Run,
    SpecRequirement,
    Task,
)
from .project_workspace import ProjectWorkspace
from .spec_identity import natural_key
from .spec_lifecycle import Actor
from .subprocess_windows import no_console_kwargs
from .utils import short_id

AWAITING = "awaiting"
ACCEPTED = "accepted"
REJECTED = "rejected"
#: A send-back's outcome for a piece the reviewer did not name as failing
#: (`each-piece-of-evidence-is-judged-on-its-own`): kept at its commit, neither accepted nor rejected.
#: It never counts as accepted; the requirement it served needs a new piece at the next commit.
HELD = "held"

# Where artifacts go, beneath the project directory. A tree an operator can open, diff, move and
# archive with ordinary tools — which is most of why the database does not hold the content.
EVIDENCE_ROOT = "evidence"


class EvidenceRefusedError(RuntimeError):  # noqa: N818 - "refused" is the outcome, not a fault
    """Something that may not be recorded or decided, with the reason stated.

    `http_status` is how a refusal that is *not* about authority overrides a route's default. The
    decision routes answer 403, which is right for the two capability refusals — no grant, and an
    agent deciding about its own work — and wrong for a malformed enum. An agent reading the status
    code rather than the body concluded it lacked permission and stopped retrying, when all it had
    to do was spell the value correctly (`scripts/drive/FINDINGS.md`, F8). None means "whatever the
    route would have sent", so adding a refusal never silently changes an existing one.
    """

    def __init__(self, message: str, *, code: str, http_status: Optional[int] = None) -> None:
        self.code = code
        self.http_status = http_status
        super().__init__(message)


@dataclass(kw_only=True)
class Footprint:
    kind: str
    #: Where `entries` came from (`drift-watches-the-files-its-evidence-is-about` D7). Required, with
    #: no default, so no constructor can write the NULL that means "recorded before watching".
    watched_from: List[str]
    commit_sha: Optional[str] = None
    branch: Optional[str] = None
    entries: Dict[str, str] = None  # type: ignore[assignment]
    reachable_from_main: Optional[bool] = None
    #: Whether the commit was named by the recorder, not taken as the checkout's HEAD (F761).
    commit_named: Optional[bool] = None


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


async def _refuse_a_reviewer_recording(
    session: AsyncSession, run_id: str, task_id: str, requirement: SpecRequirement
) -> None:
    """Refuse evidence for a task from the run reviewing that task (F500).

    A reviewer judges the evidence the task's author recorded. Evidence it records itself is
    evidence it then approves: one fresh `awaiting` row was enough to make a rejected requirement's
    evidence no longer all rejected, which lifted the block on it, and the reviewer approved over
    the operator's rejection.
    """
    from .run_task_binding import review_task_for_run

    run = await session.get(Run, run_id)
    if run is None or await review_task_for_run(session, run) != task_id:
        return
    raise EvidenceRefusedError(
        f"This run is reviewing {task_id}, and a reviewer judges the evidence the task's author "
        f"recorded rather than recording its own. If you reproduced a piece of it on the task's "
        f"current commit, accept that piece with your reproduction (`decide_evidence` with "
        f"`command`, `output` and `commit`). If no recorded evidence demonstrates part of "
        f"{requirement.identifier}, that part goes back to its builder: move {task_id} to "
        f"revision_needed, naming the missing piece in `notes` (and in `failing_pieces` where a "
        f"recorded piece claims it).",
        code="reviewer_records_evidence",
    )


#: What `covers` may say (vis-D5): the piece demonstrates the requirement wholly, or only part of it.
COVERS = ("full", "partial")
#: The output is kept as its tail: a run's verdict is at its end (design D2).
OUTPUT_TAIL = 4000
OUTPUT_CUT_MARKER = "[earlier output cut]\n"
COMMAND_MAX = 2000
#: How long one git a footprint asks (where the evidence's commit is, whether a branch holds it) may
#: take. Past it the footprint falls back to what the locator names, with no commit.
FOOTPRINT_GIT_TIMEOUT_SECONDS = 15


def check_covers(covers: Optional[str]) -> Optional[str]:
    """`covers` normalised, or a refusal naming what is permitted."""
    value = (covers or "").strip().lower()
    if not value:
        return None
    if value not in COVERS:
        raise EvidenceRefusedError(
            f"covers {covers!r} is not permitted (permitted: {', '.join(COVERS)}); say `partial` "
            "when the piece demonstrates only part of the requirement",
            code="unknown_covers",
            http_status=422,
        )
    return value


def output_tail(output: Optional[str]) -> Optional[str]:
    """The last `OUTPUT_TAIL` characters of *output*, marked when anything before them was cut."""
    if output is None or not output.strip():
        return None
    if len(output) <= OUTPUT_TAIL:
        return output
    return OUTPUT_CUT_MARKER + output[-OUTPUT_TAIL:]


# --- The tests a piece names, and its probe ------------------------------------------------------
# `evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible`, FR-1, FR-5, FR-6 and
# the Contract's evidence view. Running the probe is `evidence_probe`'s; what it found is read here.

#: A named test expected to fail on the old code, and one expected to pass there too (FR-1). An id
#: recorded with no mark is `fails_first`.
FAILS_FIRST = "fails_first"
GUARD = "guard"
TEST_EXPECTS = (FAILS_FIRST, GUARD)
#: The most test ids one piece may name (the Contract), and the longest id (`test_history`'s).
MAX_TESTS = 50
TEST_ID_MAX = 1024

#: A probed test's outcome on the old code (FR-4): failed at its assertion, errored before it,
#: passed, or not named by the report.
OUTCOME_FAILED = "failed"
OUTCOME_ERRORED = "errored"
OUTCOME_PASSED = "passed"
OUTCOME_NOT_RUN = "not_run"
PROBE_OUTCOMES = (OUTCOME_FAILED, OUTCOME_ERRORED, OUTCOME_PASSED, OUTCOME_NOT_RUN)

#: An `evidence_probes` row's state, and why a piece was not probed (FR-5).
PROBE_RUNNING = "running"
PROBE_PROBED = "probed"
PROBE_NOT_PROBED = "not_probed"
PROBE_STATES = (PROBE_RUNNING, PROBE_PROBED, PROBE_NOT_PROBED)
NO_TESTS = "no_tests"
NO_RERUN_CHECK = "no_rerun_check"
ID_NOT_PASSABLE = "id_not_passable"
DID_NOT_FINISH = "did_not_finish"
PROBE_REASONS = (NO_TESTS, NO_RERUN_CHECK, ID_NOT_PASSABLE, DID_NOT_FINISH)


def check_tests(tests: Optional[Sequence[Any]]) -> Optional[List[Dict[str, str]]]:
    """*tests* as stored: `[{"id", "expect"}]` in the order given, an unmarked id `fails_first`
    and a repeated id kept once; `None` for none. Each item is a mapping or a model with `id` and
    `expect`. Refused 422: `invalid_expect` for a mark that is neither `fails_first` nor `guard`,
    `invalid_test_id` for an empty or overlong id, `too_many_tests` past `MAX_TESTS`."""
    if not tests:
        return None
    stored: List[Dict[str, str]] = []
    seen: set = set()
    for item in tests:
        raw = item if isinstance(item, dict) else {"id": item.id, "expect": item.expect}
        test_id = str(raw.get("id") or "").strip()
        if not test_id or len(test_id) > TEST_ID_MAX:
            raise EvidenceRefusedError(
                f"a named test needs an id of 1 to {TEST_ID_MAX} characters, as the project's "
                f"check reports it (`tests.test_x::test_y`); got {test_id[:80]!r}",
                code="invalid_test_id",
                http_status=422,
            )
        mark = raw.get("expect")
        expect = str(mark).strip().lower() if mark else FAILS_FIRST
        if expect not in TEST_EXPECTS:
            raise EvidenceRefusedError(
                f"test {test_id!r} is marked {mark!r}, which is not a mark (marks: "
                f"{', '.join(TEST_EXPECTS)}): `fails_first` for a test that fails on the code "
                "before the change, `guard` for one that passes there too",
                code="invalid_expect",
                http_status=422,
            )
        if test_id in seen:
            continue
        seen.add(test_id)
        stored.append({"id": test_id, "expect": expect})
    if len(stored) > MAX_TESTS:
        raise EvidenceRefusedError(
            f"a piece of evidence names at most {MAX_TESTS} tests; this one names {len(stored)}. "
            "Name the tests that demonstrate the requirement, or split the piece",
            code="too_many_tests",
            http_status=422,
        )
    return stored


def flagged(expect: str, outcome: str) -> bool:
    """Whether a probed test's *outcome* contradicts its mark (FR-6): a fails-first test is
    expected only to fail at its assertion, and a guard not to fail or error."""
    if expect == GUARD:
        return outcome in (OUTCOME_FAILED, OUTCOME_ERRORED)
    return outcome != OUTCOME_FAILED


def probe_view(evidence: RequirementEvidence, probe: Optional[EvidenceProbe]) -> Dict[str, Any]:
    """The evidence view's `probe` (the Contract). *probe* is the evidence's newest
    `evidence_probes` row, or `None`: then evidence naming no tests reads `not_probed: no_tests`,
    and evidence naming tests that no hand-in has probed yet reads `not_probed` with no reason.
    Results are flagged first, then in the order recorded."""
    if probe is None:
        named = bool(evidence.tests)
        return {
            "state": PROBE_NOT_PROBED,
            "reason": None if named else NO_TESTS,
            "detail": (
                "no hand-in has probed it since it was recorded"
                if named
                else "the evidence names no tests"
            ),
            "check": None,
            "base_commit": None,
            "results": [],
        }
    results = []
    for item in probe.results or []:
        if not isinstance(item, dict):
            continue
        expect = str(item.get("expect") or FAILS_FIRST)
        outcome = str(item.get("outcome") or OUTCOME_NOT_RUN)
        results.append(
            {
                "id": item.get("id"),
                "expect": expect,
                "outcome": outcome,
                "flagged": flagged(expect, outcome),
            }
        )
    # Stable, so each group keeps the recorded order.
    results.sort(key=lambda result: not result["flagged"])
    return {
        "state": probe.state,
        "reason": probe.reason,
        "detail": probe.detail,
        "check": probe.check_name,
        "base_commit": probe.base_commit,
        "results": results,
    }


async def newest_probes(
    session: AsyncSession, evidence_ids: Sequence[str]
) -> Dict[str, EvidenceProbe]:
    """Each of *evidence_ids*' newest `evidence_probes` row, by evidence id; absent where none."""
    if not evidence_ids:
        return {}
    rows = (
        (
            await session.execute(
                select(EvidenceProbe)
                .where(EvidenceProbe.evidence_id.in_(list(evidence_ids)))
                .order_by(EvidenceProbe.started_at, EvidenceProbe.id)
            )
        )
        .scalars()
        .all()
    )
    return {row.evidence_id: row for row in rows}


async def record(
    session: AsyncSession,
    requirement: SpecRequirement,
    *,
    kind: str,
    actor: Actor,
    locator: str = "",
    summary: str = "",
    task_id: Optional[str] = None,
    workspace: Optional[ProjectWorkspace] = None,
    main_branch: Optional[str] = None,
    commit: Optional[str] = None,
    command: Optional[str] = None,
    output: Optional[str] = None,
    covers: Optional[str] = None,
    tests: Optional[Sequence[Any]] = None,
    awaiting: bool = False,
) -> RequirementEvidence:
    """Store one piece of evidence against the requirement's *current* digest.

    *awaiting* lands an operator's piece `awaiting` like an agent's, for a claim the operator wants
    judged rather than an observation of their own: closing tasks as already built (`already_built`)
    records that the work is on the main branch, and somebody checks it.

    *command*, *output* and *covers* are what it takes to judge the piece (vis-D5): the output is
    kept as its tail (`output_tail`), and *covers* is `full`, `partial` or absent (`check_covers`).
    *tests* are the test ids the piece names, each with its mark (`check_tests`).

    *commit* is an operator naming the commit that did the work while the locator names a file
    (F529); it outranks a commit the locator names, and is verified the same way.

    *main_branch* is the project's configured main line; both recording routes pass it, so the
    footprint's reachability and rule 3's branch diff ask the branch drift compares against.

    An operator recording evidence is recording their own observation, so it is
    accepted on arrival — there is nobody else for it to await. An agent's lands
    `awaiting` regardless of how confidently it was described.

    The footprint is read *before* the row is created, because it is half of what says whether this
    piece has already been recorded — see `duplicate_of`.

    **An operator whose `locator` names a commit is footprinted at that commit** (finding F71), not
    at whatever their checkout is sitting on. See `_take_footprint`.
    """
    if requirement.state != "active":
        raise EvidenceRefusedError(
            f"{requirement.identifier} is retired; there is nothing left to demonstrate",
            code="requirement_retired",
        )
    covers = check_covers(covers)
    named_tests = check_tests(tests)
    command = (command or "").strip()[:COMMAND_MAX] or None
    output = output_tail(output)

    if task_id:
        # The row holds the stored id, which is what reviews and merges look evidence up by.
        task_id = await readable_ids.resolve(session, requirement.project_id, task_id)
    if task_id is None:
        # The run already knows its task, so an agent that did not repeat it is not ambiguous --
        # only quiet. Without this the row lands with `task_id` NULL and `commit_for_task_review`,
        # which selects on that column, reports the task as having no evidence at all (F74).
        task_id = await task_bound_to_run(session, actor.run_id)

    if actor.kind == "agent" and actor.run_id and task_id:
        await _refuse_a_reviewer_recording(session, actor.run_id, task_id, requirement)

    taken: Optional[Footprint] = None
    if workspace is not None and kind != "operator_signoff":
        # Design D7: the directory this actor's run was actually given, when there was a run.
        # The footprint's git runs off the loop (`blocking`, D1) and returns a plain `Footprint`.
        recorded_dir = await recorded_workspace_dir(session, actor.run_id)
        taken = await blocking.run(
            _take_footprint,
            workspace,
            actor,
            locator,
            recorded_dir,
            task_id,
            main_branch=main_branch,
            commit=commit,
        )
        if actor.kind == "agent":
            await blocking.run(_refuse_off_task_branch, workspace.root, taken, task_id)
        own: Optional[RequirementEvidence] = None
        if actor.kind == "agent" and actor.run_id:
            # D2: this run's own matching row, looked up by run rather than taken from the oldest
            # match, which in a new turn that starts at the previous turn's snapshot is the
            # previous run's row.
            own = await duplicate_of(
                session,
                requirement,
                task_id=task_id,
                commit_sha=taken.commit_sha,
                actor=actor,
                run_id=actor.run_id,
            )
        if own is not None and own.review_state == AWAITING and own.digest == requirement.digest:
            # Same run, same checkout, same task, same actor, and under `decide`'s live-run
            # refusal nobody can have decided it. Revise it in place. `outside_writes` is passed
            # because `_apply_footprint` writes the column on every mapping and `None` means not
            # observed: omitting it would erase what `capture_footprint` recorded.
            own.kind = kind
            own.locator = locator
            own.summary = summary
            own.command = command
            own.output = output
            own.covers = covers
            own.tests = named_tests
            own.produced_at = datetime.now(timezone.utc)
            footprint = (
                (
                    await session.execute(
                        select(EvidenceFootprint).where(EvidenceFootprint.evidence_id == own.id)
                    )
                )
                .scalars()
                .first()
            )
            _apply_footprint(
                session,
                own,
                taken,
                footprint,
                outside_writes=await outside_writes_for_run(session, own.run_id),
            )
            own.revised = True  # type: ignore[attr-defined]  # a marker for the route, not a column
            return own

        # A same-run row recorded against another wording is not this demonstration: the old one
        # goes stale through the digest, and this records a new row.
        already = None
        if own is None or own.digest == requirement.digest:
            already = await duplicate_of(
                session,
                requirement,
                task_id=task_id,
                commit_sha=taken.commit_sha,
                actor=actor,
            )
        if already is not None and await _checkout_will_be_snapshotted_dirty(
            session, actor, workspace
        ):
            # D5: the turn's changed checkout is committed when it ends, and this row is re-pointed
            # at that commit, which is not the commit `already` names.
            already = None
        if already is not None:
            if actor.kind == "agent":
                remedy = (
                    "If the work has changed since, record again once it has: the Hub commits "
                    "your changed checkout when this turn ends, and evidence recorded after a "
                    "change names the new commit."
                )
            else:
                remedy = (
                    "If the work has moved on, commit it first so the new evidence names the "
                    "commit it demonstrates."
                )
            raise EvidenceRefusedError(
                f"{already.id} already records evidence for {requirement.identifier} on this task "
                f"at this commit, and is {already.review_state}. Recording the same demonstration "
                f"twice makes the reviewer decide once per copy and overstates "
                f"{requirement.identifier}'s evidence count. If the wording is wrong, say so on "
                f"that piece; {remedy[0].lower()}{remedy[1:]}",
                code="duplicate_evidence",
            )

    evidence = RequirementEvidence(
        id=f"ev-{short_id()}",
        project_id=requirement.project_id,
        requirement_id=requirement.id,
        digest=requirement.digest,
        digest_version=requirement.digest_version,
        kind=kind,
        locator=locator,
        summary=summary,
        actor_kind=actor.kind,
        actor=actor.name or "",
        run_id=actor.run_id,
        task_id=task_id,
        review_state=ACCEPTED if actor.kind == "operator" and not awaiting else AWAITING,
        command=command,
        output=output,
        covers=covers,
        tests=named_tests,
    )
    session.add(evidence)
    await session.flush()
    await _serve_requirement_of_own_document(session, requirement, task_id, actor)

    if evidence.review_state == ACCEPTED:
        session.add(
            EvidenceReview(
                id=f"evr-{short_id()}",
                project_id=evidence.project_id,
                evidence_id=evidence.id,
                decision=ACCEPTED,
                actor_kind=actor.kind,
                actor=actor.name or "",
                run_id=actor.run_id,
                reason="recorded by the operator",
            )
        )

    if workspace is not None and kind != "operator_signoff":
        await capture_footprint(session, evidence, workspace, taken=taken)

    return evidence


async def _serve_requirement_of_own_document(
    session: AsyncSession,
    requirement: SpecRequirement,
    task_id: Optional[str],
    actor: Actor,
) -> None:
    """Evidence a task records against a requirement of its own document links that requirement to it.

    `task_integration._targets` merges the evidence of the requirements a task is linked to, so
    evidence for one the document gained after the task was created merged nothing (2026-10-26,
    FR-11 and FR-12 of the spec-page mock). Linking when it is recorded, rather than widening that
    query, leaves one rule for what a task serves, and the task's requirement links say it.
    Evidence for another document's requirement is not the task's to serve, and is left alone.
    """
    if not task_id:
        return
    task = await session.get(Task, task_id)
    if (
        task is None
        or not task.spec_document_id
        or task.spec_document_id != requirement.document_id
    ):
        return
    from . import requirement_links

    await requirement_links.link(session, task, [requirement], actor=actor)


async def duplicate_of(
    session: AsyncSession,
    requirement: SpecRequirement,
    *,
    task_id: Optional[str],
    commit_sha: Optional[str],
    actor: Optional[Actor] = None,
    run_id: Optional[str] = None,
) -> Optional[RequirementEvidence]:
    """The evidence a new piece would merely repeat, if there is one.

    `run_id` narrows the match to rows that run recorded: `record` asks for a run's own row first,
    since the oldest match may be another run's.

    Same requirement, same task, same commit, **same actor** is the narrowest key that means "this
    demonstrates nothing the record does not already hold": the requirement fixes what is being
    shown, the task fixes which piece of work is showing it, the commit fixes the state of the code
    it was shown against, and the actor fixes whose demonstration it is. Observed live — `builder`
    recorded FR-1 unprompted on its first turn and again when asked, near-identical prose, both
    stored, both `awaiting`, coverage reading `evidence_count: 2, accepted_count: 0`
    (`scripts/drive/FINDINGS.md`, F7).

    **Actor is in the key because a confirmation is not a copy** (F75). A review turn runs in a
    detached checkout of the very commit under review, so a reviewer that checks the work itself
    produces the same requirement, task and commit as the author it is checking — and without this
    the one actor whose evidence the record most needs is the one refused. That case was
    unreachable while agent evidence carried no task at all (F74) and appeared the moment it did.

    Note the existing `digest` column is *not* this check and never was. It pins the requirement's
    wording at production time, which is the mechanism behind staleness — a different and
    well-designed thing that happens to be equal across duplicates for the same reason it is equal
    across two genuinely distinct demonstrations.

    Silent — returns None — where any part of the key is unknown. A project with no repository has
    no commit, and evidence recorded against no task has nothing to be a second copy *of*; guessing
    in either case would refuse a first piece of evidence, which is far worse than accepting a
    second.

    A `rejected` piece never matches. It was judged inadequate, and a re-record at the same commit
    with a better summary is the honest response to that judgement rather than a duplicate of it.
    Nor does a `held` one: it counts for nothing, and its requirement needs a piece the next verdict
    can judge, so refusing that piece as a copy would leave the requirement no way to be shown.
    """
    if not task_id or not commit_sha or actor is None:
        return None
    query = (
        select(RequirementEvidence)
        .join(EvidenceFootprint, EvidenceFootprint.evidence_id == RequirementEvidence.id)
        .where(RequirementEvidence.requirement_id == requirement.id)
        .where(RequirementEvidence.task_id == task_id)
        .where(EvidenceFootprint.commit_sha == commit_sha)
        .where(RequirementEvidence.actor_kind == actor.kind)
        .where(RequirementEvidence.actor == (actor.name or ""))
        .where(RequirementEvidence.review_state.notin_((REJECTED, HELD)))
    )
    if run_id is not None:
        query = query.where(RequirementEvidence.run_id == run_id)
    result = await session.execute(
        query.order_by(RequirementEvidence.produced_at, RequirementEvidence.id).limit(1)
    )
    return result.scalars().first()


async def _checkout_will_be_snapshotted_dirty(
    session: AsyncSession, actor: Actor, workspace: ProjectWorkspace
) -> bool:
    """Does this agent's run hold uncommitted changes the Hub will commit when the turn ends?

    Only where the turn is snapshotted: the run's recorded directory (`Run.workspace_dir`) still
    exists and lies under the task or agent checkouts, never the review checkouts or the project's
    own directory, which `_execute_run` does not commit. `False` where the question cannot be
    answered, so the fallback is today's refusal. Agents only: an operator's sentence says to
    commit.
    """
    if actor.kind != "agent" or not actor.run_id:
        return False
    recorded = await recorded_workspace_dir(session, actor.run_id)
    if not recorded:
        return False
    directory = Path(recorded)
    if not directory.is_dir():
        return False
    resolved = directory.resolve(strict=False)
    for root in (
        worktrees.task_root(workspace.root),
        worktrees.worktree_root(workspace.root),
    ):
        try:
            resolved.relative_to(root.resolve(strict=False))
        except ValueError:
            continue
        status = await blocking.run(_git, directory, "status", "--porcelain")
        return bool(status and status.strip())
    return False


def _take_footprint(
    workspace: ProjectWorkspace,
    actor: Actor,
    locator: str,
    recorded_dir: Optional[str] = None,
    task_id: Optional[str] = None,
    *,
    main_branch: Optional[str] = None,
    commit: Optional[str] = None,
) -> Footprint:
    """The footprint this evidence should carry, given who is recording it and what they named.

    **Finding F71, found live 2026-08-27.** An operator recorded evidence whose `locator` was the
    full sha of the commit carrying the fix, and the footprint captured their own checkout's `HEAD`
    instead — an unrelated earlier commit, still carrying the bug. Nothing refused and nothing
    warned: `commit_for_task_review` then returned that commit with `resolved: True`, so a review
    turn would have been checked out to the pre-fix tree with total, unearned confidence, and
    `reachable_from_main: 1` would have told `task_integration` the fix was already on `master`. The
    error runs the other way just as easily — a checkout *ahead* of the described work footprints a
    fix as demonstrated when it is not.

    So a named commit wins over the checkout, because it is the operator's own explicit statement of
    which tree the evidence is about, and the checkout was only ever a fallback for when nothing
    said otherwise. `footprint_root`'s docstring makes that fallback's reasoning explicit — *"if
    they are on a feature branch that is where they observed the thing"* — and a locator naming a
    commit is strictly better information than that inference.

    **Refuses rather than falling back** when the locator names a commit this repository does not
    have. Falling back to `HEAD` there would reproduce F71 exactly, in the one case where the
    operator has said most clearly what they meant; and a footprint that silently describes a
    different tree than the one named is worse than no evidence at all, because the review path
    trusts it.

    **Operators only.** An agent's footprint is deliberately its worktree's `HEAD`, uncommitted work
    and all, and `restamp_run_footprints` corrects it once the commit exists — a locator-named
    commit would fight that mechanism rather than improve it.
    """
    named = (commit or locator_commit(locator)) if actor.kind == "operator" else None
    return read_evidence_footprint(
        workspace,
        actor.kind,
        actor.name or "",
        recorded_dir,
        task_id,
        named=named,
        locator=locator,
        main_branch=main_branch,
    )


def _refuse_off_task_branch(root: Path, taken: Footprint, task_id: Optional[str]) -> None:
    """Refuse a run's evidence for a task whose branch does not hold the commit it tested (FR-8).

    The footprint is the recording run's own checkout whatever task is named, so evidence for one
    task could name another's commit and become the newest one approval lands. Asked once, when the
    evidence is recorded, so a later rebase of the branch does not undo it. A task with no branch
    (`is_reachable_from` answers None) and a footprint with no commit are recorded as before.
    """
    task_branch = _task_branch_of(task_id)
    commit = taken.commit_sha
    if not task_branch or taken.kind != "git" or not commit:
        return
    if is_reachable_from(root, commit, f"refs/heads/{task_branch}") is not False:
        return
    raise EvidenceRefusedError(
        f"this run's checkout is at commit {commit[:12]}, which is not on {task_branch}, the "
        f"branch of {task_id}. Evidence is recorded against the commit the run tested, and "
        f"approving {task_id} lands the commit its evidence names, so this would land work that is "
        f"not {task_id}'s. Record it from a checkout of {task_branch} (its tip, or a commit on it), "
        f"or name the task whose branch this commit is on.",
        code="evidence_off_task_branch",
        http_status=409,
    )


def _task_branch_of(task_id: Optional[str]) -> Optional[str]:
    """The branch a task's work is kept on, or None for no task or an id the product did not mint."""
    if not task_id:
        return None
    try:
        return worktrees.task_branch_name(task_id)
    except ValueError:
        return None


def read_evidence_footprint(
    workspace: ProjectWorkspace,
    actor_kind: str,
    actor: str,
    recorded_dir: Optional[str],
    task_id: Optional[str],
    *,
    named: Optional[str] = None,
    locator: str = "",
    main_branch: Optional[str] = None,
) -> Footprint:
    """The one place a piece of evidence's footprint is read, so record and capture cannot disagree.

    In order (design D3): (1) the run's recorded directory, while it exists; (2) for an agent bound
    to a task whose directory is gone, the project root read at the tip of the task's own branch,
    where `release_task_workspace` snapshotted the work (F166); (3) `footprint_root`'s fallback, as
    it always was. `named` is an operator's locator commit (F71); it is verified in whichever root
    was chosen and refused, never fallen back from.
    """
    task_branch = _task_branch_of(task_id)
    root = footprint_root(workspace, actor_kind, actor, recorded_dir)
    at: Optional[str] = None
    if not (recorded_dir and Path(recorded_dir).is_dir()) and actor_kind == "agent" and task_branch:
        tip = _git(workspace.root, "rev-parse", "--verify", f"refs/heads/{task_branch}")
        if tip:
            root, at = workspace.root, tip
    if named is None:
        return read_footprint(
            root, at=at, task_branch=task_branch, locator=locator, main_branch=main_branch
        )

    resolved = _git(root, "rev-parse", "--verify", f"{named}^{{commit}}")
    if resolved is None:
        raise EvidenceRefusedError(
            f"this evidence names commit {named}, and that commit is not in this "
            f"project's repository. Recording it would footprint the checkout's own HEAD instead, "
            f"which describes a different tree than the one named — and a review of this task "
            f"would then be handed that tree as though it were the work. Fetch or push the commit "
            f"first, or name a commit this repository has.",
            code="locator_commit_unknown",
        )
    return read_footprint(
        root,
        at=resolved,
        task_branch=task_branch,
        locator=locator,
        named=resolved,
        main_branch=main_branch,
    )


def footprint_root(
    workspace: ProjectWorkspace,
    actor_kind: str,
    actor: str,
    recorded_dir: Optional[str] = None,
) -> Path:
    """The directory whose HEAD is the work this evidence is about, as far as one directory can be.

    **It is where the work was done, not a claim that all of it landed there.** A run is given this
    directory; it is not walled into it, and a write that leaves it is recorded rather than
    prevented. So where the producing run's `outside_workspace_writes` is non-empty, this root names
    a tree that is missing some of what the run did — and the footprint says so on its own row
    rather than being moved somewhere else, because there may be several other trees, one of them
    may be the operator's own checkout, and picking one would be the "silently describes a tree
    other than the one named" failure with extra steps (design D7).

    An agent works in its own checkout, on its own branch. Reading the *project* directory instead
    names whatever the operator happens to be sitting on — which on a fresh project is the main
    branch, so the footprint claims the work is already in the product and integration then merges a
    commit into itself. That was observed live on 2026-08-13.

    The operator keeps the project directory, and that is right rather than merely convenient: it is
    their own checkout, and if they are on a feature branch that is where they observed the thing.
    It is also safe by construction — git refuses to check out a branch already checked out in a
    linked worktree, so the project checkout can never *be* an agent's branch.

    **`recorded_dir` is the directory the run actually executed in (`Run.workspace_dir`, design
    D7), and it wins when it still exists.** Passed in as a plain value rather than looked up here,
    for the same reason D1 passes the base and prerequisite commits into `worktrees`: the answer
    depends on database state and this function is synchronous and git-only.

    It replaces a derivation that has no correct form once work is isolated per task. Deriving from
    the agent's name gives the per-agent checkout, which is not where a task-bound turn ran; and
    **it is already wrong today for a reviewer**, whose evidence is footprinted at its own worktree
    rather than at the detached review checkout it actually inspected. A recorded fact answers the
    task workspace, the per-agent workspace, a grandfathered task, a review checkout and a project
    with no repository with one rule.

    The fallback is deliberate and load-bearing in two cases at once: a run predating the column
    (never recorded), and a task checkout that has since been **released**, whose directory is
    gone by design (D5). Both land on the behaviour this function already had rather than on a
    path that does not exist.
    """
    if recorded_dir:
        candidate = Path(recorded_dir)
        if candidate.is_dir():
            return candidate
    if actor_kind != "agent" or not actor:
        return workspace.root
    return worktrees.existing_worktree(workspace.root, actor) or workspace.root


async def recorded_workspace_dir(session: AsyncSession, run_id: Optional[str]) -> Optional[str]:
    """The directory a run *started* in, or None when there is no run or it predates the column.

    Where it was put, not where it stayed: `Run.workspace_dir` makes no containment claim, and
    `outside_writes_for_run` below is the separate fact about what left (design D6).
    """
    if not run_id:
        return None
    return await session.scalar(select(Run.workspace_dir).where(Run.id == run_id))


async def outside_writes_for_run(session: AsyncSession, run_id: Optional[str]) -> Optional[Any]:
    """What a run wrote outside its own workspace, or None when nobody was watching.

    The same one-row read as `recorded_workspace_dir`, on the same row, because the two answers
    describe one run's relationship to one directory: where it was told to work, and what it wrote
    elsewhere anyway.

    `Run.outside_workspace_writes`'s two readings survive this: `None` is *not observed* — no run,
    a run predating the column, or a posture nobody was recording for — and `[]` is *observed, and
    nothing left the workspace*. A caller that collapses them turns "we did not look" into "we
    looked and it was clean", which is the confinement claim this change exists to avoid making.
    Both a missing row and a NULL column arrive here as `None`, and both mean the same thing.
    """
    if not run_id:
        return None
    return await session.scalar(select(Run.outside_workspace_writes).where(Run.id == run_id))


async def task_bound_to_run(session: AsyncSession, run_id: Optional[str]) -> Optional[str]:
    """The task a run was started for, or None when there is no run and for an operator.

    An operator has no run, so this is how the fallback stays a fallback: their evidence is still
    task-less unless they say otherwise, which is what `POST /spec/evidence` has always meant for
    them.
    """
    if not run_id:
        return None
    return await session.scalar(select(Run.task_id).where(Run.id == run_id))


def _apply_footprint(
    session: AsyncSession,
    evidence: RequirementEvidence,
    taken: Footprint,
    existing: Optional[EvidenceFootprint] = None,
    outside_writes: Optional[Any] = None,
) -> EvidenceFootprint:
    """Write *taken* onto *evidence*'s footprint, creating the row where there is none.

    One place maps a `Footprint` onto a row, so capture and re-capture cannot come to disagree about
    what a footprint means. `restamp_run_footprints` needs the create branch as well as the update
    one: where the workspace could not be resolved at record time the evidence exists with no
    footprint at all.

    `outside_writes` is an **explicit parameter rather than a field on `Footprint`** (design D11).
    `Footprint` is what `read_footprint` builds out of git alone; what a run wrote outside its
    workspace is database state on `Run`, which git cannot derive — so a `Footprint` carrying it
    would leave `restamp_run_footprints` fabricating a value it has no git source for. Both call
    sites read it from the run instead and pass what they read.

    It is written on every mapping, like every other column this function owns, so a re-stamp
    cannot leave a row half-describing an older reading. `None` is *not observed* and is what a
    caller with nothing to pass says; it is not the same claim as `[]`.
    """
    row = existing
    if row is None:
        row = EvidenceFootprint(
            id=f"efp-{short_id()}",
            project_id=evidence.project_id,
            evidence_id=evidence.id,
        )
        session.add(row)
    row.kind = taken.kind
    row.commit_sha = taken.commit_sha
    row.branch = taken.branch
    row.entries = taken.entries or {}
    row.reachable_from_main = taken.reachable_from_main
    row.watched_from = list(taken.watched_from)
    row.commit_named = taken.commit_named
    row.outside_workspace_writes = outside_writes
    return row


async def capture_footprint(
    session: AsyncSession,
    evidence: RequirementEvidence,
    workspace: ProjectWorkspace,
    *,
    taken: Optional[Footprint] = None,
    main_branch: Optional[str] = None,
) -> Optional[EvidenceFootprint]:
    """What the implementation looked like when this evidence was produced.

    The root is derived from the evidence row rather than passed in, so the footprint and the
    evidence it hangs off cannot come to disagree about whose work is being described — and any
    later caller (a backfill, a re-capture) gets the right answer without knowing this rule exists.

    Mid-turn this necessarily names the commit the turn *started* from, because the agent's work is
    still uncommitted — see `restamp_run_footprints`, which corrects it once the commit exists.

    `taken` is for the one caller that has already read it: `record` needs the commit *before* the
    row exists, to answer the duplicate check, and re-reading here would spend a second set of git
    calls to learn the same answer. It is the same read, derived from the same root — `record`
    passes the actor it is about to write onto the row.

    What the run wrote outside its workspace is read here regardless of `taken`, because `taken`
    only spares the *git* read: it is a `Footprint`, and this is state on `Run` that no caller has
    already resolved (design D11). The footprint is deliberately still taken at the same root and
    the evidence is deliberately not refused (design D7) — what changes is that the row stops
    implying it describes everything the run did.
    """
    if evidence.kind == "operator_signoff":
        return None
    outside_writes = await outside_writes_for_run(session, evidence.run_id)
    if taken is None:
        # Resolved from the evidence row, keeping this function's stated principle: a later caller
        # gets the right answer without knowing the rule exists (design D7).
        recorded_dir = await recorded_workspace_dir(session, evidence.run_id)
        taken = await blocking.run(
            read_evidence_footprint,
            workspace,
            evidence.actor_kind,
            evidence.actor,
            recorded_dir,
            evidence.task_id,
            locator=evidence.locator or "",
            main_branch=main_branch,
        )
    return _apply_footprint(session, evidence, taken, outside_writes=outside_writes)


def _git(root: Path, *args: str) -> Optional[str]:
    try:
        result = traces.run(
            # UTF-8 and unquoted paths, whatever the locale: a cp1252 decode of git's bytes was a 500
            # on some content and mojibake on the rest, and a quoted path matched no header (F760).
            ["git", "-c", "core.quotepath=off", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=FOOTPRINT_GIT_TIMEOUT_SECONDS,
            check=False,
            **no_console_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def tree_entries(root: Path, ref: str) -> Optional[Dict[str, str]]:
    """`{path: blob id}` at *ref*, or `None` when *ref* does not resolve here.

    One parser, two callers: capture reads `HEAD`, drift reads the branch a stored footprint names.
    Two parses would eventually disagree about what a footprint means.
    """
    listing = _git(root, "ls-tree", "-r", ref)
    if listing is None:
        return None
    entries: Dict[str, str] = {}
    for line in listing.splitlines():
        # "<mode> blob <sha>\t<path>"
        head, _, path = line.partition("\t")
        parts = head.split()
        if len(parts) == 3 and path:
            entries[path] = parts[2]
    return entries


#: Where a locator's words are split (D1''): whitespace and the punctuation prose wraps paths in.
_LOCATOR_SPLIT = re.compile(r"[\s,;()\[\]{}\"'`<>|]+")
#: A pytest node suffix or a trailing line reference: `path::test_x`, `path:12`, `path:12-30`.
_LOCATOR_SUFFIX = re.compile(r"(::.*|:\d+(-\d+)?)$")


def _locator_paths(locator: str, paths) -> List[str]:
    """The paths among *paths* that *locator* names, word by word (D1'').

    A word counts only when it is a path in the tree, or a directory prefix of paths in it. Nothing
    is guessed from a word that is not there -- the refusal `_COMMIT_ISH`'s comment makes about
    reading a path as a revision, made here about reading prose as a path.
    """
    known = list(paths)
    chosen: List[str] = []
    for raw in _LOCATOR_SPLIT.split(locator or ""):
        token = _LOCATOR_SUFFIX.sub("", raw.strip().replace("\\", "/"))
        while token.startswith("./"):
            token = token[2:]
        token = token.rstrip("/")
        if token in ("", "."):
            continue
        if token in known:
            matches = [token]
        else:
            prefix = token + "/"
            matches = [path for path in known if path.startswith(prefix)]
        for path in matches:
            if path not in chosen:
                chosen.append(path)
    return chosen


def _main_ref(root: Path, main_branch: Optional[str]) -> Optional[str]:
    """The main line to compare against: the configured branch when it resolves, else the guess."""
    for name in ([main_branch] if main_branch else []) + list(MAIN_BRANCH_NAMES):
        if name and _git(root, "rev-parse", "--verify", name):
            return name
    return None


#: The diff route's cap (`diff-of-the-work`): a vendored tree must not stall the route or the page.
DIFF_MAX_BYTES = 400_000
#: How many merges on main's first-parent chain are searched for the one that brought a commit in.
DIFF_MERGE_SEARCH = 300


def _line_of_work_base(root: Path, commit: str, main: str) -> Optional[str]:
    """Where *commit*'s line of work left *main* (design D3 of `evidence-carries-...`).

    Unmerged, that is their merge base. Merged, the merge base is the commit itself, so the base is
    found from the first merge on main's first-parent chain whose second parent reaches the commit:
    its first parent is main as it stood before the work came in. A fast-forward leaves no such
    merge, and the commit's own parent stands in.
    """
    if _git(root, "merge-base", "--is-ancestor", commit, main) is None:
        return _git(root, "merge-base", main, commit)
    merges = (_git(root, "rev-list", "--first-parent", "--merges", "--reverse", main) or "").split()
    for merge in merges[-DIFF_MERGE_SEARCH:]:
        second = _git(root, "rev-parse", "--verify", f"{merge}^2")
        brought_in = (
            second
            and _git(root, "merge-base", "--is-ancestor", commit, second) is not None
            and _git(root, "merge-base", "--is-ancestor", commit, f"{merge}^1") is None
        )
        if brought_in:
            return _git(root, "merge-base", f"{merge}^1", commit)
    return _git(root, "rev-parse", "--verify", f"{commit}^")


def work_diff(
    root: Path,
    commit: Optional[str],
    main_branch: Optional[str],
    *,
    unnamed_branch: Optional[str] = None,
    unnamed: bool = False,
) -> Dict[str, Any]:
    """`{files: [{path, status, patch}], base, commit, truncated, reason}` for the work *commit*
    carries on its line of work. Never raises: a missing commit or repository is a `reason`.

    *unnamed_branch* is the branch a piece that named no commit was recorded on. When that is the
    main line, its footprint's commit is whatever HEAD happened to be, already on main, and its
    parent is no base for work that piece never did (F761). It answers no files and says so.
    *unnamed* is the same case whichever branch the checkout was on (F852): a task checkout cut at
    main's tip is on its own branch, yet its HEAD is a commit on main's own first-parent chain. The
    Hub merges with `--no-ff`, so work it integrated is never on that chain, and a commit that is has
    not been merged in. (`reachable_from_main` cannot say: the merge-time refresh overwrites it.)
    """
    empty: Dict[str, Any] = {"files": [], "base": None, "commit": commit, "truncated": False}
    if not commit:
        return {**empty, "reason": "this piece names no commit, so there is no work to diff"}
    if _git(root, "rev-parse", "--verify", f"{commit}^{{commit}}") is None:
        return {**empty, "reason": f"commit {commit[:12]} is not in this repository"}
    main = _main_ref(root, main_branch)
    on_main_line = bool(
        unnamed_branch and unnamed_branch == main and is_reachable_from(root, commit, main)
    )
    if on_main_line or (unnamed and main and _merge_into(root, commit, main) == commit):
        where = unnamed_branch or main
        return {
            **empty,
            "reason": (
                f"this piece names no commit; it was recorded with the checkout at "
                f"{commit[:12]} on {where}, already on the main line, which is not work of its own, "
                f"so there is no work to diff"
            ),
        }
    base = _line_of_work_base(root, commit, main) if main else None
    if base is None:
        base = _git(root, "rev-parse", "--verify", f"{commit}^")
    if base is None:
        return {**empty, "reason": "the commit has no parent to compare against"}
    names = _git(root, "diff", "--name-status", "--no-renames", base, commit) or ""
    patch = _git(root, "diff", "--no-color", "--no-renames", "-U3", base, commit) or ""
    truncated = len(patch.encode("utf-8")) > DIFF_MAX_BYTES
    if truncated:
        patch = patch.encode("utf-8")[:DIFF_MAX_BYTES].decode("utf-8", "ignore")
    patches: Dict[str, str] = {}
    for chunk in re.split(r"(?m)^(?=diff --git )", patch):
        match = re.match(r"diff --git a/(.+?) b/(.+)$", chunk.split("\n", 1)[0])
        if match:
            patches[match.group(2)] = chunk.rstrip("\n")
    files = []
    for line in names.splitlines():
        status, _, path = line.partition("\t")
        if path:
            files.append({"path": path, "status": status[:1], "patch": patches.get(path, "")})
    return {
        "files": files,
        "base": base,
        "commit": commit,
        "truncated": truncated,
        "reason": None if files else "the work changed no files against its base",
    }


def _commit_paths(root: Path, commit: str) -> List[str]:
    """The paths *commit* changed; for a merge, against its first parent (`--no-ff` integration)."""
    listed = _git(
        root,
        "diff-tree",
        "--no-commit-id",
        "--name-only",
        "-r",
        "--root",
        "--diff-merges=first-parent",
        commit,
    )
    return [line for line in (listed or "").splitlines() if line.strip()]


def branch_paths(root: Path, commit: str, main_branch: Optional[str]) -> Optional[List[str]]:
    """The paths changed on *commit*'s line of work since it left the main line, or None when the
    commit is already on the main line or there is no main line to measure from (rule 3)."""
    main = _main_ref(root, main_branch)
    if main is None or is_reachable_from(root, commit, main) is not False:
        return None
    base = _git(root, "merge-base", main, commit)
    if not base:
        return None
    listed = _git(root, "diff", "--name-only", base, commit)
    return [line for line in (listed or "").splitlines() if line.strip()]


def watched_files(
    root: Path,
    commit: str,
    tree: Dict[str, str],
    *,
    locator: str = "",
    named: Optional[str] = None,
    main_branch: Optional[str] = None,
    branch_changes: Optional[List[str]] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """What a git footprint at *commit* watches, and where that came from (D1', D1'', D2).

    The **first** source that names a file in *tree*, not their union: (1) the locator's words;
    (2) the commit an operator's locator named, as `--diff-merges=first-parent` sees it; (3) the
    branch's changes since it left the main line. A union made every agent row watch its task's whole
    diff (measured on `:8000`: one shared file in 22 of 46 rows' watch sets). None -> watches nothing.

    *branch_changes* lets a caller computing many rows at one commit (the run-end re-stamp) pass rule
    3's answer once. Every git call goes through `_git`, which answers None on failure: recording is
    never refused over what it watches.
    """
    chosen = _locator_paths(locator, tree)
    if chosen:
        return {path: tree[path] for path in chosen}, ["locator"]
    if named:
        changed = [path for path in _commit_paths(root, named) if path in tree]
        if changed:
            return {path: tree[path] for path in changed}, ["commit"]
    if branch_changes is None:
        branch_changes = branch_paths(root, commit, main_branch)
    changed = [path for path in (branch_changes or []) if path in tree]
    if changed:
        return {path: tree[path] for path in changed}, ["branch"]
    return {}, []


def read_footprint(
    root: Path,
    *,
    at: Optional[str] = None,
    task_branch: Optional[str] = None,
    locator: str = "",
    named: Optional[str] = None,
    main_branch: Optional[str] = None,
) -> Footprint:
    """The footprint of a workspace, by whichever of the two shapes applies.

    A project without a repository is a supported first-class case
    (`2026-08-12-run-without-a-git-repository`), and a git-only implementation
    would leave every one of them permanently unverifiable — so both ship
    together rather than one now and one later.

    `entries` are the files the evidence is about (`watched_files`), not the whole tree: a whole
    tree made one unrelated commit a drift candidate for every piece of evidence at once (F427).

    `at` describes a commit the caller *named* rather than the one the checkout happens to be
    sitting on (finding F71). It must already be resolved — `record` verifies it and refuses rather
    than falling back, because a silent fallback to `HEAD` is the whole defect. `named` is the same
    commit when an operator's locator named it, which is what lets rule 2 watch what it changed.

    `reachable_from_main` asks the configured *main_branch* when given, as the re-stamp and the
    refresh do, so the flag and the basis drift compares against name the same branch (D3).
    """
    commit = _git(root, "rev-parse", at or "HEAD")
    if commit:
        branch = "" if at else (_git(root, "rev-parse", "--abbrev-ref", "HEAD") or "")
        if at or branch in ("", "HEAD"):
            # A named commit, or a detached checkout (`--abbrev-ref` answers the literal `HEAD`):
            # resolve the line of work rather than record git's spelling of "none" (D1, D2).
            branch = line_of_work(root, commit, task_branch=task_branch)
        entries, watched_from = watched_files(
            root,
            commit,
            tree_entries(root, commit) or {},
            locator=locator,
            named=named,
            main_branch=main_branch,
        )
        return Footprint(
            kind="git",
            commit_sha=commit,
            branch=branch,
            entries=entries,
            watched_from=watched_from,
            reachable_from_main=(
                is_reachable_from(root, commit, main_branch)
                if main_branch
                else is_reachable_from_main(root, commit)
            ),
            commit_named=bool(named),
        )

    if at:
        # A named commit in a directory with no repository at all. Nothing can be said about it, and
        # a path-hash footprint of the working tree would describe something else entirely.
        return Footprint(kind="paths", entries={}, watched_from=[], reachable_from_main=None)

    # No repository: only the locator can name files (rule 1), hashed as `hash_tree` would.
    hashes = hash_paths(root, _locator_paths(locator, _relative_files(root)))
    return Footprint(
        kind="paths",
        entries=hashes,
        watched_from=["locator"] if hashes else [],
        reachable_from_main=None,
    )


#: A locator that is a bare git object name, and nothing else. Deliberately narrow: `locator` is a
#: free-form field that usually holds a *path* (`evidence_locator_exists` resolves it as one), so
#: anything looser would start reading file names as revisions. A branch name is not accepted for
#: exactly that reason — `cart.py` and `feature/x` are both plausible paths, and guessing which is
#: meant is the kind of judgement this product does not make on the operator's behalf.
_COMMIT_ISH = re.compile(r"^[0-9a-f]{7,40}$")


def locator_commit(locator: str) -> Optional[str]:
    """The commit *locator* names, or `None` when it names something that is not a commit."""
    candidate = (locator or "").strip()
    return candidate if _COMMIT_ISH.match(candidate) else None


def line_of_work(root: Path, commit: str, *, task_branch: Optional[str] = None) -> str:
    """The local branch *commit* is on, or `""` when git cannot say which one (design D2).

    The one branch whose tip is the commit; else the task's own branch if it contains the commit;
    else the one local branch containing it; else `""`. `""` is the only spelling of "no known line
    of work" — never git's `HEAD` — because `task_integration` groups by this string. Built on
    `for-each-ref refs/heads`, which lists only real branches: `branch --points-at` also lists
    `(HEAD detached at …)` when the checkout is detached at the commit.
    """

    def _names(*args: str) -> List[str]:
        listed = _git(root, "for-each-ref", "--format=%(refname:short)", *args, "refs/heads")
        return [line.strip() for line in (listed or "").splitlines() if line.strip()]

    tips = _names("--points-at", commit)
    if len(tips) == 1:
        return tips[0]
    if task_branch and is_reachable_from(root, commit, f"refs/heads/{task_branch}") is True:
        return task_branch
    containing = _names("--contains", commit)
    return containing[0] if len(containing) == 1 else ""


# The names a project's main line of work goes by, in the order they are tried. Nothing here guesses
# beyond this list: an answer of "no main branch found" is reported as unknown rather than as "not
# integrated", because those are different facts and only one of them is about the work.
MAIN_BRANCH_NAMES = ("main", "master")


def is_reachable_from(root: Path, commit: str, branch: str) -> Optional[bool]:
    """Whether `commit` is an ancestor of `branch`.

    `None` when `branch` does not resolve in this repository — unknown, which is
    not the same as `False`.

    Split out from `is_reachable_from_main` so that integration and reporting ask
    the same question of the same code. Integration targets a *configured*
    branch; reporting falls back to a guess. Two implementations of "is it
    already in there?" would eventually answer differently, and the one that
    mattered would be whichever the merge consulted.
    """
    # The branch is resolved to a commit first, and the ancestry asked of the commit: for two commit
    # ids the answer never changes, so it is remembered (`git_facts`, D4); a name never is.
    tip = git_facts.resolved(root, branch, lambda: _git(root, "rev-parse", "--verify", branch))
    if tip is None:
        return None

    def _ask() -> Optional[int]:
        try:
            result = traces.run(
                ["git", "merge-base", "--is-ancestor", commit, tip],
                cwd=str(root),
                capture_output=True,
                timeout=FOOTPRINT_GIT_TIMEOUT_SECONDS,
                check=False,
                **no_console_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return result.returncode

    if git_facts.is_full_sha(commit) and git_facts.is_full_sha(tip):
        # 0 and 1 are git's answers; anything else (a commit it lacks, a crash) is not a fact.
        code = git_facts.fact(
            ("ancestor", git_facts.root_key(root), commit, tip), _ask, keep=lambda c: c in (0, 1)
        )
    else:
        code = _ask()
    if code is None:
        return None
    return code == 0


def is_reachable_from_main(root: Path, commit: str) -> Optional[bool]:
    """Whether `commit` is an ancestor of the project's main branch.

    `None` when there is no main branch to compare against — unknown, which is
    not the same as `False`. Reporting "not integrated" for a project that simply
    does not use a main branch would be an accusation about a choice.
    """
    for name in MAIN_BRANCH_NAMES:
        answer = is_reachable_from(root, commit, name)
        if answer is not None:
            return answer
    return None


# A tree walk is bounded so a project directory that happens to contain a large build output cannot
# turn recording one screenshot into a minutes-long stat storm.
MAX_HASHED_FILES = 2000
SKIP_DIRECTORIES = {".git", ".agentweave", "node_modules", "__pycache__", ".venv", "dist", "build"}


def _relative_files(root: Path) -> List[str]:
    """Every file under *root* a footprint could name, bounded and skipping what `hash_tree` skips."""
    files: List[str] = []
    for path in sorted(root.rglob("*")):
        if len(files) >= MAX_HASHED_FILES:
            break
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(part in SKIP_DIRECTORIES for part in relative.parts):
            continue
        files.append(relative.as_posix())
    return files


def hash_paths(root: Path, paths) -> Dict[str, str]:
    """A content hash of each of *paths* under *root*; a file that cannot be read is left out, and a
    missing one is simply absent, which `_changed` reads as moved."""
    hashes: Dict[str, str] = {}
    for relative in paths:
        try:
            hashes[relative] = hashlib.sha256((root / relative).read_bytes()).hexdigest()
        except OSError:
            continue
    return hashes


def hash_tree(root: Path) -> Dict[str, str]:
    """A content hash per file, for a project that is not a repository."""
    hashes: Dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if len(hashes) >= MAX_HASHED_FILES:
            break
        if not path.is_file():
            continue
        if any(part in SKIP_DIRECTORIES for part in path.relative_to(root).parts):
            continue
        try:
            hashes[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
        except OSError:
            continue
    return hashes


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------


async def completion_warnings(
    session: AsyncSession, task: Any, run_id: Optional[str] = None
) -> List[str]:
    """What a completion of *task* is told about its evidence (F1141): each requirement it serves
    whose evidence from this task is only held or rejected, or names only a commit older than the
    task branch's tip. Approval refuses held evidence and merges the commit evidence names, so
    without this the reviewer found it and sent the task back for bookkeeping. It warns; it never
    refuses. A requirement with no evidence from this task is not named, nor one with evidence
    *run_id* (the completing run) recorded: its commit is restamped when the turn ends.
    """
    from . import project_workspace, task_integration
    from .db.models import EvidenceFootprint, SpecRequirement, TaskRequirementLink

    links = (
        (
            await session.execute(
                select(SpecRequirement)
                .join(TaskRequirementLink, TaskRequirementLink.requirement_id == SpecRequirement.id)
                .where(TaskRequirementLink.task_id == task.id)
            )
        )
        .scalars()
        .all()
    )
    if not links:
        return []
    tip: Optional[str] = None
    try:
        root = (await project_workspace.resolve_project_workspace(session, task.project_id)).root
        tip = await asyncio.to_thread(task_integration.task_branch_tip, root, task.id)
    except Exception:  # noqa: BLE001 -- no tip read: only the held and rejected cases are named
        tip = None
    warnings: List[str] = []
    for requirement in sorted(links, key=lambda r: natural_key(r.identifier or "")):
        rows = (
            (
                await session.execute(
                    select(RequirementEvidence).where(
                        RequirementEvidence.requirement_id == requirement.id,
                        RequirementEvidence.task_id == task.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            continue
        live = [row for row in rows if row.review_state in (AWAITING, ACCEPTED)]
        name = requirement.identifier or requirement.key
        if not live:
            states = sorted({row.review_state for row in rows})
            warnings.append(
                f"{name} has only {' and '.join(states)} evidence from this task: record it again "
                "at this commit, or the review cannot approve it."
            )
            continue
        if tip is None or (run_id and any(row.run_id == run_id for row in live)):
            continue
        commits = {
            sha
            for sha in (
                await session.execute(
                    select(EvidenceFootprint.commit_sha).where(
                        EvidenceFootprint.evidence_id.in_([row.id for row in live])
                    )
                )
            ).scalars()
            if sha
        }
        if commits and tip not in commits:
            older = ", ".join(sorted(sha[:12] for sha in commits))
            warnings.append(
                f"{name}'s evidence names only an older commit ({older}), not this task's tip "
                f"{tip[:12]}: record it again at this commit, or approval merges the older work."
            )
    return warnings


async def may_accept(session: AsyncSession, project_id: str, actor: Actor) -> bool:
    """Whether this actor may accept evidence at all."""
    if actor.kind == "operator":
        return True
    if actor.kind != "agent" or not actor.name:
        return False
    agent = (
        (
            await session.execute(
                select(Agent).where(Agent.project_id == project_id, Agent.name == actor.name)
            )
        )
        .scalars()
        .first()
    )
    return bool(agent and agent.can_accept_evidence)


@dataclass(kw_only=True)
class Reproduction:
    """What a reviewer ran itself, and what it corrects, on an acceptance (FR-1, FR-3).

    `commit` is the commit it ran on; omitted, the HEAD of the directory its run was given. `summary`
    and `covers` correct the author's, which the evidence row keeps as recorded.
    """

    command: Optional[str] = None
    output: Optional[str] = None
    commit: Optional[str] = None
    summary: Optional[str] = None
    covers: Optional[str] = None

    def normalised(self) -> "Reproduction":
        return Reproduction(
            command=(self.command or "").strip()[:COMMAND_MAX] or None,
            output=output_tail(self.output),
            commit=(self.commit or "").strip() or None,
            summary=(self.summary or "").strip() or None,
            covers=check_covers(self.covers),
        )

    @property
    def empty(self) -> bool:
        return not any((self.command, self.output, self.commit, self.summary, self.covers))


async def _shares_author_profile(
    session: AsyncSession, evidence: RequirementEvidence, actor: Actor
) -> Optional[str]:
    """The profile an agent *actor* shares with the agent that recorded *evidence*, or None.

    By profile, not name (FR-9): a folded name counts as its profile, so a profile authored every
    piece recorded under a name folded into it, before the fold as well as after."""
    from .agent_profiles import shared_profile

    if actor.kind != "agent" or evidence.actor_kind != "agent" or not actor.name:
        return None
    profile = await shared_profile(session, evidence.project_id, actor.name, evidence.actor)
    if profile is None:
        return None
    if await _another_thread(session, evidence, actor):
        return None
    return profile


async def _another_thread(
    session: AsyncSession, evidence: RequirementEvidence, actor: Actor
) -> bool:
    """Whether *actor* runs in a thread other than the one that recorded *evidence*
    (`a-two-profile-build-cannot-deadlock-and-a-stall-says-so`, FR-2): another thread of the
    checker profile is another agent and may decide it. Never for the task's builder profile,
    whose every thread stays off its review (FR-1), and never where either thread is unknown
    (D1: the name, never permission)."""
    from .agent_profiles import shared_profile
    from .task_transition_service import builder_profile, lineages_of_runs, same_thread

    if not evidence.run_id or not actor.run_id:
        return False
    lineages = await lineages_of_runs(session, [evidence.run_id, actor.run_id])
    if same_thread(lineages.get(evidence.run_id), lineages.get(actor.run_id)):
        return False
    task = await session.get(Task, evidence.task_id) if evidence.task_id else None
    builder = await builder_profile(session, task) if task is not None else None
    return not (
        builder and await shared_profile(session, evidence.project_id, actor.name or "", builder)
    )


async def _refuse_own_evidence(
    session: AsyncSession, evidence: RequirementEvidence, actor: Actor
) -> None:
    """An agent decides no evidence its own profile recorded. Checked after the grant and the
    review, where the same-name refusal always stood, so a reproduction by a run not reviewing the
    task is still refused `reproduction_not_reviewing` whoever recorded the piece."""
    profile = await _shares_author_profile(session, evidence, actor)
    if profile is None:
        return
    if actor.name == evidence.actor:
        from .task_transition_service import lineages_of_runs

        if evidence.run_id and actor.run_id:
            lineages = await lineages_of_runs(session, [evidence.run_id, actor.run_id])
            if lineages.get(actor.run_id) and lineages.get(actor.run_id) == lineages.get(
                evidence.run_id
            ):
                raise EvidenceRefusedError(
                    f"an agent cannot accept evidence it produced: this thread of "
                    f"{actor.name!r} recorded {evidence.id}; another thread of the checker "
                    f"profile, another agent or the operator decides",
                    code="self_acceptance",
                )
        raise EvidenceRefusedError(
            "an agent cannot accept evidence it produced; another agent or the operator decides",
            code="self_acceptance",
        )
    from .agent_profiles import counts_as

    raise EvidenceRefusedError(
        f"an agent cannot accept evidence its own profile produced: "
        f"{counts_as(actor.name or '', evidence.actor, profile)}, and {evidence.actor!r} recorded "
        f"{evidence.id}; another profile or the operator decides",
        code="self_acceptance",
    )


async def _reviews_the_task(
    session: AsyncSession, actor: Actor, evidence: RequirementEvidence
) -> bool:
    """Whether *actor*'s run was started to review the task *evidence* was recorded for."""
    from .run_task_binding import review_task_for_run

    if actor.kind != "agent" or not actor.run_id or not evidence.task_id:
        return False
    run = await session.get(Run, actor.run_id)
    return run is not None and await review_task_for_run(session, run) == evidence.task_id


async def _refuse_over_an_operator_rejection(
    session: AsyncSession, evidence: RequirementEvidence
) -> None:
    """F500, kept on the requirement (D2): the operator rejected evidence for this requirement on
    this task, and a reviewer's acceptance of another piece would lift that block."""
    rejected = await session.scalar(
        select(EvidenceReview.evidence_id)
        .join(RequirementEvidence, RequirementEvidence.id == EvidenceReview.evidence_id)
        .where(
            RequirementEvidence.requirement_id == evidence.requirement_id,
            RequirementEvidence.task_id == evidence.task_id,
            RequirementEvidence.review_state == REJECTED,
            EvidenceReview.actor_kind == "operator",
            EvidenceReview.decision == REJECTED,
        )
        .limit(1)
    )
    if rejected is None:
        return
    requirement = await session.get(SpecRequirement, evidence.requirement_id)
    name = (requirement.identifier if requirement is not None else None) or "this requirement"
    raise EvidenceRefusedError(
        f"the operator rejected {rejected} for {name} on {evidence.task_id}, so a reviewer cannot "
        f"accept evidence for {name} there: the operator's rejection stands until its author "
        f"records evidence the operator's decision allows. Send {evidence.task_id} back with "
        f"revision_needed, naming what was rejected and why.",
        code="operator_rejected_requirement",
        http_status=409,
    )


def _refuse_a_filled_gap(evidence: RequirementEvidence, reproduction: Reproduction) -> None:
    """D3, FR-5: a piece its author said covers only part of the requirement is not made whole by
    the reviewer. The part no recorded evidence demonstrates goes back to the builder."""
    if reproduction.covers == "full" and (evidence.covers or "") == "partial":
        raise EvidenceRefusedError(
            f"{evidence.id} covers only part of its requirement, as its author recorded it, and a "
            f"reviewer does not make it whole: no recorded evidence demonstrates the rest. Send "
            f"{evidence.task_id} back with revision_needed, naming the missing piece in `notes`, "
            f"so its builder demonstrates it. Accepting this piece as `partial` stays open.",
            code="missing_piece",
            http_status=409,
        )


@dataclass(frozen=True)
class _Anchor:
    commit: str
    previous: Optional[str]
    taken: Optional[Footprint]


def _verify_reproduction_commit(
    root: Path,
    named: str,
    *,
    task_branch: str,
    recorded: Optional[str],
    locator: str,
    main_branch: Optional[str],
) -> _Anchor:
    """FR-2: *named* resolved, on the task's own branch and at or after *recorded*, with the
    footprint it re-anchors the evidence to (None where it is the recorded commit itself)."""
    resolved = _git(root, "rev-parse", "--verify", f"{named}^{{commit}}")
    if resolved is None:
        raise EvidenceRefusedError(
            f"reproduction commit {named} is not in this project's repository; name the commit "
            f"you ran the reproduction on",
            code="reproduction_commit_unknown",
            http_status=409,
        )
    if is_reachable_from(root, resolved, f"refs/heads/{task_branch}") is not True:
        raise EvidenceRefusedError(
            f"reproduction commit {resolved[:12]} is not on {task_branch}, the task's own branch. "
            f"Acceptance decides what lands, so a reproduction names a commit of the task under "
            f"review; check out that branch's tip and run it there",
            code="reproduction_commit_off_branch",
            http_status=409,
        )
    if (
        recorded
        and resolved != recorded
        and is_reachable_from(root, recorded, resolved) is not True
    ):
        raise EvidenceRefusedError(
            f"reproduction commit {resolved[:12]} is before {recorded[:12]}, the commit this "
            f"evidence was recorded at. A reproduction re-anchors the evidence forward, onto the "
            f"task's current work, never back; run it at {recorded[:12]} or later",
            code="reproduction_commit_before_evidence",
            http_status=409,
        )
    if resolved == recorded:
        return _Anchor(commit=resolved, previous=recorded, taken=None)
    taken = read_footprint(
        root, at=resolved, task_branch=task_branch, locator=locator, main_branch=main_branch
    )
    return _Anchor(commit=resolved, previous=recorded, taken=taken)


async def _anchor_for(
    session: AsyncSession,
    evidence: RequirementEvidence,
    reproduction: Reproduction,
    actor: Actor,
) -> Tuple[_Anchor, Optional[EvidenceFootprint]]:
    """Where a reviewer's reproduction re-anchors *evidence*, verified (FR-1, FR-2). Reads only."""
    from . import project_workspace
    from .db.models import Project

    task_branch = _task_branch_of(evidence.task_id)
    try:
        workspace = await project_workspace.resolve_project_workspace(session, evidence.project_id)
    except (
        Exception
    ) as exc:  # noqa: BLE001 -- a refusal: without the repository nothing is verified
        raise EvidenceRefusedError(
            f"the project's repository could not be located ({exc}), so the reproduction's commit "
            "cannot be verified",
            code="reproduction_commit_unknown",
            http_status=409,
        ) from exc
    if task_branch is None:
        raise EvidenceRefusedError(
            f"{evidence.id} belongs to no task branch, so a reproduction has no work to re-anchor to",
            code="reproduction_commit_off_branch",
            http_status=409,
        )
    named = reproduction.commit
    if named is None:
        recorded_dir = await recorded_workspace_dir(session, actor.run_id)
        if recorded_dir and Path(recorded_dir).is_dir():
            named = await blocking.run(_git, Path(recorded_dir), "rev-parse", "HEAD")
    if not named:
        raise EvidenceRefusedError(
            "the reproduction names no commit, and the directory this run was given has none to "
            "read: name the commit you ran it on (`commit`)",
            code="reproduction_commit_unknown",
            http_status=422,
        )
    footprint = (
        (
            await session.execute(
                select(EvidenceFootprint).where(EvidenceFootprint.evidence_id == evidence.id)
            )
        )
        .scalars()
        .first()
    )
    recorded = (
        footprint.commit_sha
        if footprint is not None and footprint.kind == "git" and footprint.commit_sha
        else None
    )
    project = await session.get(Project, evidence.project_id)
    anchor = await blocking.run(
        _verify_reproduction_commit,
        workspace.root,
        named,
        task_branch=task_branch,
        recorded=recorded,
        locator=evidence.locator or "",
        main_branch=project.main_branch if project is not None else None,
    )
    return anchor, footprint


async def decide(
    session: AsyncSession,
    evidence: RequirementEvidence,
    *,
    decision: str,
    actor: Actor,
    reason: str = "",
    reproduction: Optional[Reproduction] = None,
) -> EvidenceReview:
    """Accept or reject one piece of evidence, and record who decided.

    The two refusals here are the whole capability model: an actor without the
    grant cannot decide, and an agent cannot decide about its own work. Both are
    checked on agent *identity*, because every turn an agent takes is a new run
    and a run-based check is satisfied by an agent simply continuing.

    **A decided piece is the operator's to overturn, with a reason** (F692): an agent decides only
    `awaiting` evidence, the same decision twice is refused, and **evidence recorded for an earlier
    wording is never accepted** (its digest no longer matches the requirement's).

    A `held` piece (K: a send-back did not name it as failing) is no decision to overturn: the
    operator decides it as an awaiting one, accepting with no reason and rejecting with one; an
    agent leaves it to be recorded again at the next commit.

    *reproduction* is a reviewer verifying rather than authoring (`evidence-review-sends-work-back-
    only-for-what-is-wrong-with-it`, D1): the run reviewing the evidence's task accepts it with what
    it ran itself, at a commit of the task's own branch at or after the recorded one (FR-2), and the
    evidence's footprint is re-anchored there, so approval lands that commit (FR-1). The review is
    the judgement, so the grant is not asked; every other refusal here still is, and it is refused
    over the operator's rejection of the requirement on the task (FR-4) and for a partial piece
    claimed whole (FR-5). The author's record stays on the row; the reviewer's is on the review.
    """
    if reproduction is not None:
        reproduction = reproduction.normalised()
        if reproduction.empty:
            reproduction = None
    if decision not in (ACCEPTED, REJECTED):
        # Names what would work, the way `model_catalog.validate_overrides` names the permitted
        # `permission_mode` values. The product's own stated principle — "a refusal the author
        # cannot act on produces a retry loop, which is the failure mode the prose contract had"
        # (`spec_payload.py`) — was honoured there and not here.
        raise EvidenceRefusedError(
            f"{decision!r} is not a permitted evidence decision "
            f"(permitted: {', '.join(sorted((ACCEPTED, REJECTED)))})",
            code="unknown_decision",
            # A malformed enum is a validation error, not an authorisation one.
            http_status=422,
        )

    if reproduction is not None:
        if decision != ACCEPTED:
            raise EvidenceRefusedError(
                "a reproduction accompanies an acceptance; a piece that does not hold up is sent "
                "back with the verdict (`revision_needed`, naming it in `failing_pieces`)",
                code="reproduction_needs_acceptance",
                http_status=422,
            )
        if not await _reviews_the_task(session, actor, evidence):
            raise EvidenceRefusedError(
                f"only the run reviewing {evidence.task_id or 'its task'} accepts {evidence.id} "
                "with its own reproduction",
                code="reproduction_not_reviewing",
            )
    elif not await may_accept(session, evidence.project_id, actor):
        raise EvidenceRefusedError(
            "accepting evidence is the operator's, or an agent the operator has granted it. "
            "A project that has granted no agent still has the operator.",
            code="acceptance_not_granted",
        )

    await _refuse_own_evidence(session, evidence, actor)

    previous = evidence.review_state
    if previous == HELD and actor.kind != "operator":
        raise EvidenceRefusedError(
            f"{evidence.id} is held: its task was sent back without naming it as failing, and its "
            "author records it again at the next commit, where the next verdict judges it. Only "
            "the operator decides a held piece.",
            code="held_evidence",
            http_status=409,
        )
    if previous not in (AWAITING, HELD):
        # F692: a decided piece is decided. Only the operator reverses a decision, and only by
        # saying why -- the sweep's granted tester flipped a rejection to accepted in silence.
        if actor.kind != "operator":
            raise EvidenceRefusedError(
                f"{evidence.id} is already {previous}; an agent decides only evidence that is "
                "awaiting. Only the operator overturns a decision.",
                code="already_decided",
                http_status=409,
            )
        if previous == decision:
            raise EvidenceRefusedError(
                f"{evidence.id} is already {previous}",
                code="already_decided",
                http_status=409,
            )
        if not reason.strip():
            raise EvidenceRefusedError(
                f"{evidence.id} is {previous}; overturning a decision needs a reason: say why "
                "the earlier decision was wrong (set `reason`)",
                code="overturn_needs_reason",
                http_status=422,
            )

    if decision == ACCEPTED:
        # F692: evidence recorded for an earlier wording demonstrates a requirement that no longer
        # says that. Rejecting it stays open; accepting it would count a stale demonstration.
        requirement = await session.get(SpecRequirement, evidence.requirement_id)
        if requirement is not None and evidence.digest != requirement.digest:
            name = requirement.identifier or "its requirement"
            if await spec_index.stale_cause(session, requirement.id, evidence.digest) == (
                spec_index.CRITERIA
            ):
                # F833: the statement stands; its acceptance criteria are what moved.
                said = (
                    f"{evidence.id} was recorded before the acceptance criteria of {name} "
                    "changed (its statement is unchanged); it cannot be accepted. Record new "
                    "evidence against the current criteria."
                )
            else:
                said = (
                    f"{evidence.id} was recorded for an earlier wording of {name}, which has "
                    "been reworded since; it cannot be accepted. Record new evidence against "
                    "the current wording."
                )
            raise EvidenceRefusedError(
                said,
                code="evidence_stale",
                http_status=409,
            )

    if decision == ACCEPTED and actor.kind != "operator":
        # FR-7 of `evidence-review-sends-work-back-only-for-what-is-wrong-with-it`: a drive
        # baseline listing a check that was not reached, or passed before the build, is not
        # accepted. The operator's acceptance is unchanged (a non-goal of that change).
        from . import drive_baseline

        # Only the acceptance drive's baseline is a pre-build run: another task's run of the drive
        # is after the build, where its checks pass, and is not held to failing (TTCMW-5).
        owner = (
            await session.get(Task, evidence.task_id)
            if evidence.task_id and drive_baseline.is_baseline(evidence)
            else None
        )
        if owner is not None and await drive_baseline.is_acceptance_drive(session, owner):
            # Checks named for the document's guard criteria are exempt (operator, 2026-11-17).
            bad = drive_baseline.bad_checks(
                evidence, await drive_baseline.guard_keys(session, owner)
            )
            if bad:
                raise EvidenceRefusedError(
                    drive_baseline.not_failing_sentence(owner.id, bad),
                    code=drive_baseline.NOT_FAILING,
                    http_status=409,
                )

    if decision == REJECTED and not reason.strip():
        # A rejection is the author's only signal of what to fix (it reads it back through
        # `list_evidence`); recorded blank it leaves a retry loop. After the capability refusals,
        # so a caller without the grant is told that first. Acceptance may stay silent.
        raise EvidenceRefusedError(
            "a rejection needs a reason: say what is wrong with this evidence, so its author "
            "can fix it (set `reason`)",
            code="rejection_needs_reason",
            http_status=422,
        )

    if evidence.run_id and run_liveness.run_is_live(evidence.run_id):
        # After the refusals above: an ungranted or self-deciding agent is told the refusal
        # that does not clear with time first. Noted in the same synchronous stretch as the check,
        # so the pop that clears the run cannot fall between them (D7).
        if actor.kind == "agent" and actor.name and actor.run_id:
            run_liveness.note_decision_waiter(
                evidence.run_id,
                agent=actor.name,
                refusing_run_id=actor.run_id,
                evidence_id=evidence.id,
            )
        raise EvidenceRefusedError(
            f"{evidence.id} was recorded by run {evidence.run_id}, which is still running. Its "
            "commit is re-pointed at the work when that run ends, so a decision now would judge a "
            "commit the Hub is about to replace. Decide once the run has ended"
            + ("; you will be sent a note when it does." if actor.kind == "agent" else ".")
            + " If that run is stuck — hung, or waiting on an answer nobody is giving — stopping "
            "it ends it, and the decision is then open.",
            code="recording_run_live",
            http_status=409,
        )

    anchor: Optional[_Anchor] = None
    if reproduction is not None:
        # Every refusal before any write: a refused acceptance leaves the evidence as it was.
        await _refuse_over_an_operator_rejection(session, evidence)
        _refuse_a_filled_gap(evidence, reproduction)
        anchor, footprint = await _anchor_for(session, evidence, reproduction, actor)
        if anchor.taken is not None:
            _apply_footprint(
                session,
                evidence,
                anchor.taken,
                footprint,
                outside_writes=footprint.outside_workspace_writes if footprint else None,
            )

    review = EvidenceReview(
        id=f"evr-{short_id()}",
        project_id=evidence.project_id,
        evidence_id=evidence.id,
        decision=decision,
        actor_kind=actor.kind,
        actor=actor.name or "",
        run_id=actor.run_id,
        reason=reason,
    )
    if reproduction is not None and anchor is not None:
        review.reproduction_command = reproduction.command
        review.reproduction_output = reproduction.output
        review.reproduction_commit = anchor.commit
        review.anchored_from_commit = anchor.previous
        review.corrected_summary = reproduction.summary
        review.corrected_covers = reproduction.covers
    session.add(review)
    # Materialised from the append-only reviews so coverage is a join rather than a correlated
    # subquery. `evidence_reviews` is what governs; this follows it.
    evidence.review_state = decision
    if decision == REJECTED:
        # F759: a drift candidate asks whether the code moved away from what *accepted* evidence
        # showed. Rejecting the piece answers it; left open it outranks `rejected` in the coverage
        # precedence and hid the rejection from the approval gate.
        await session.execute(
            update(RequirementDrift)
            .where(
                RequirementDrift.evidence_id == evidence.id,
                RequirementDrift.state == "candidate",
            )
            .values(state="superseded")
        )
    return review


async def corrected_covers(session: AsyncSession, evidence_ids: Sequence[str]) -> Dict[str, str]:
    """`{evidence_id: covers}` where the review that accepted it corrected the author's `covers`.

    The latest review per piece decides, as `review_state` follows it: a correction on an acceptance
    the operator later overturned no longer speaks for the piece.
    """
    wanted = [evidence_id for evidence_id in evidence_ids if evidence_id]
    if not wanted:
        return {}
    latest: Dict[str, EvidenceReview] = {}
    for review in (
        (
            await session.execute(
                select(EvidenceReview)
                .where(EvidenceReview.evidence_id.in_(wanted))
                .order_by(EvidenceReview.sequence)
            )
        )
        .scalars()
        .all()
    ):
        latest[review.evidence_id] = review
    return {
        evidence_id: review.corrected_covers
        for evidence_id, review in latest.items()
        if review.decision == ACCEPTED and review.corrected_covers
    }


async def verdict_pieces(
    session: AsyncSession,
    task: Task,
    *,
    actor: Actor,
    decision: str,
    own_work: bool = False,
) -> List[Tuple[RequirementEvidence, str]]:
    """The pieces a verdict on *task* decides, oldest first, each with its requirement's identifier.

    Every piece recorded for the task that is still awaiting, less three that are left as they are
    for `decide`'s own reasons: one the acting agent recorded itself, one whose recording run is
    still live (its commit is about to be re-pointed), and, when accepting, one recorded for an
    earlier wording of its requirement (F751: `decide` refuses it as `evidence_stale`). Only the
    task's own pieces (D2): another task serving the same requirement keeps its evidence for its own
    reviewer.

    *own_work* is a Fast build's approval (`a-build-has-a-driver-a-level-and-its-people`, D4): no
    reviewer exists at that level, so the builder's approval accepts the builder's own pieces, and
    only a run other than the acting one still being live leaves a piece as it is.
    """
    rows = (
        await session.execute(
            select(RequirementEvidence, SpecRequirement)
            .join(SpecRequirement, SpecRequirement.id == RequirementEvidence.requirement_id)
            .where(
                RequirementEvidence.task_id == task.id,
                RequirementEvidence.review_state == AWAITING,
            )
            .order_by(RequirementEvidence.produced_at, RequirementEvidence.id)
        )
    ).all()
    pieces: List[Tuple[RequirementEvidence, str]] = []
    for evidence, requirement in rows:
        if not own_work and await _shares_author_profile(session, evidence, actor) is not None:
            continue
        if (
            evidence.run_id
            and not (own_work and evidence.run_id == actor.run_id)
            and run_liveness.run_is_live(evidence.run_id)
        ):
            continue
        if decision == ACCEPTED and evidence.digest != requirement.digest:
            continue
        pieces.append((evidence, requirement.identifier or ""))
    return pieces


async def failing_pieces_of(
    session: AsyncSession, task: Task, *, actor: Actor, named: Sequence[Tuple[str, str]]
) -> Dict[str, str]:
    """The pieces a send-back names as failing, as `{evidence_id: its reason}`.

    A piece is named by its requirement's identifier (`FR-3`: every piece of the task for it) or by
    its evidence id. Refused, never ignored, when a name matches none of the pieces this verdict
    decides, or comes with no reason: a reviewer told nothing would believe it had rejected
    something, and a rejection with no reason gives its author nothing to fix.
    """
    pieces = await verdict_pieces(session, task, actor=actor, decision=REJECTED)
    by_identifier: Dict[str, List[str]] = {}
    for evidence, identifier in pieces:
        by_identifier.setdefault(identifier, []).append(evidence.id)
    ids = {evidence.id for evidence, _identifier in pieces}
    failing: Dict[str, str] = {}
    unknown: List[str] = []
    for piece, reason in named:
        piece, reason = (piece or "").strip(), (reason or "").strip()
        if not reason:
            raise EvidenceRefusedError(
                f"{piece or 'a failing piece'} is named as failing with no reason: say what fails "
                "in its `reason`, so its author can fix it",
                code="failing_piece_needs_reason",
                http_status=422,
            )
        matched = [piece] if piece in ids else by_identifier.get(piece, [])
        if not matched:
            unknown.append(piece or "''")
        for evidence_id in matched:
            failing[evidence_id] = (
                f"{failing[evidence_id]}; {reason}" if evidence_id in failing else reason
            )
    if unknown:
        namable = sorted(by_identifier, key=natural_key)
        offered = (
            f"name one by its requirement ({', '.join(namable)}) or by its evidence id"
            if namable
            else "it has no evidence awaiting this verdict, so name none and say why in `notes`"
        )
        raise EvidenceRefusedError(
            f"{', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} not among the pieces of "
            f"evidence this verdict decides on {task.id}; {offered}",
            code="unknown_failing_piece",
            http_status=422,
        )
    return failing


async def decide_with_verdict(
    session: AsyncSession,
    task: Task,
    *,
    actor: Actor,
    decision: str,
    reason: str,
    failing: Optional[Dict[str, str]] = None,
    own_work: bool = False,
) -> List[EvidenceReview]:
    """Decide the evidence recorded for *task* with the verdict on it
    (`the-reviewers-verdict-decides-the-tasks-evidence`, vis-D4), piece by piece
    (`each-piece-of-evidence-is-judged-on-its-own`).

    *decision* `accepted` is an approval: every piece `verdict_pieces` returns is accepted with
    *reason*. *decision* `rejected` is a verdict that sends the work back: only the pieces in
    *failing* (`failing_pieces_of`: evidence id to its own reason) are rejected, each with its own
    reason, and every other piece is **held** at its commit with *reason*, the send-back's. It was
    not judged wrong, so it is not called rejected, and it never counts as accepted: its requirement
    needs a new piece at the builder's next commit. The verdict is the judgement, so the
    `can_accept_evidence` grant is not asked, and nothing waits on a second decision (F672).

    Stages the reviews in the caller's transaction; the caller commits, or rolls back with it.
    """
    if decision not in (ACCEPTED, REJECTED):
        raise ValueError(f"decision must be {ACCEPTED!r} or {REJECTED!r}, got {decision!r}")
    failing = failing or {}
    if decision == ACCEPTED and failing:
        raise ValueError("an approval accepts every piece; it cannot name any as failing")
    reason = reason.strip()
    if not reason:
        reason = (
            f"Accepted with the approval of {task.id}"
            if decision == ACCEPTED
            else f"Held with the sending back of {task.id}: not named as failing, so it is "
            "recorded again at the next commit"
        )
    reviews: List[EvidenceReview] = []
    for evidence, _identifier in await verdict_pieces(
        session, task, actor=actor, decision=decision, own_work=own_work
    ):
        if decision == ACCEPTED:
            outcome, why = ACCEPTED, reason
        elif evidence.id in failing:
            outcome, why = REJECTED, failing[evidence.id]
        else:
            outcome, why = HELD, reason
        review = EvidenceReview(
            id=f"evr-{short_id()}",
            project_id=evidence.project_id,
            evidence_id=evidence.id,
            decision=outcome,
            actor_kind=actor.kind,
            actor=actor.name or "",
            run_id=actor.run_id,
            reason=why,
        )
        session.add(review)
        evidence.review_state = outcome
        reviews.append(review)
    return reviews


async def own_accepted_commits_on_main(
    session: AsyncSession, task: Task, root: Path, main_branch: str
) -> frozenset:
    """The commits *task*'s own accepted evidence names that are already in *main_branch*.

    Read before a checks send-back takes the write lock, so no git runs under it: those pieces are
    not what failed (FR-2 of `a-checks-send-back-returns-the-task-s-accepted-evidence`), and
    `return_accepted` leaves them accepted. Unknown reachability is not on main.
    """
    shas = (
        (
            await session.execute(
                select(EvidenceFootprint.commit_sha)
                .join(RequirementEvidence, RequirementEvidence.id == EvidenceFootprint.evidence_id)
                .where(
                    RequirementEvidence.task_id == task.id,
                    RequirementEvidence.review_state == ACCEPTED,
                    EvidenceFootprint.commit_sha.isnot(None),
                    EvidenceFootprint.commit_sha != "",
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    if not shas:
        return frozenset()

    def _on_main() -> frozenset:
        return frozenset(sha for sha in shas if is_reachable_from(root, sha, main_branch) is True)

    return await blocking.run(_on_main)


@dataclass(frozen=True)
class ReturnedPiece:
    """A piece of accepted evidence a checks send-back held, with the commits it was accepted at."""

    review: EvidenceReview
    identifier: str
    commits: Tuple[str, ...]


async def return_accepted(
    session: AsyncSession,
    task: Task,
    *,
    actor: Actor,
    reason: str,
    on_main: frozenset = frozenset(),
) -> List[ReturnedPiece]:
    """Hold every accepted piece *task* itself recorded, with *reason* (the checks' report).

    Only a checks send-back calls this (`a-checks-send-back-returns-the-task-s-accepted-evidence`,
    D1): it is the finding that the accepted commits fail, and left accepted they stay what the
    checks judge and approval merges, so no fix could ever be checked (F1081). A reviewer's
    send-back never does: it decides awaiting pieces only (`decide_with_verdict`). Another task's
    evidence is never touched, nor a piece whose every commit is in *on_main*
    (`own_accepted_commits_on_main`): that work already landed and is not what failed. A piece
    naming no commit is held. Stages the reviews in the caller's transaction.
    """
    rows = (
        await session.execute(
            select(RequirementEvidence, SpecRequirement)
            .join(SpecRequirement, SpecRequirement.id == RequirementEvidence.requirement_id)
            .where(
                RequirementEvidence.task_id == task.id,
                RequirementEvidence.review_state == ACCEPTED,
            )
            .order_by(RequirementEvidence.produced_at, RequirementEvidence.id)
        )
    ).all()
    if not rows:
        return []
    commits_of: Dict[str, List[str]] = {}
    for evidence_id, sha in (
        await session.execute(
            select(EvidenceFootprint.evidence_id, EvidenceFootprint.commit_sha).where(
                EvidenceFootprint.evidence_id.in_([evidence.id for evidence, _ in rows]),
                EvidenceFootprint.commit_sha.isnot(None),
                EvidenceFootprint.commit_sha != "",
            )
        )
    ).all():
        if sha not in commits_of.setdefault(evidence_id, []):
            commits_of[evidence_id].append(sha)
    returned: List[ReturnedPiece] = []
    for evidence, requirement in rows:
        commits = tuple(commits_of.get(evidence.id, ()))
        if commits and all(sha in on_main for sha in commits):
            continue
        review = EvidenceReview(
            id=f"evr-{short_id()}",
            project_id=evidence.project_id,
            evidence_id=evidence.id,
            decision=HELD,
            actor_kind=actor.kind,
            actor=actor.name or "",
            run_id=actor.run_id,
            reason=reason,
        )
        session.add(review)
        evidence.review_state = HELD
        returned.append(ReturnedPiece(review, requirement.identifier or evidence.id, commits))
    return returned


def returned_note(returned: Sequence[ReturnedPiece]) -> Optional[str]:
    """The history's account of the accepted evidence a checks send-back returned (FR-4), or None.

    Named apart from the awaiting pieces `verdict_note` names as held, with the commits it had been
    accepted at, so the author and the next reviewer see why a requirement lost its acceptance.
    """
    if not returned:
        return None
    identifiers = sorted({piece.identifier for piece in returned}, key=natural_key)
    commits: List[str] = []
    for piece in returned:
        for sha in piece.commits:
            if sha[:7] not in commits:
                commits.append(sha[:7])
    at = f" (accepted at {', '.join(commits)})" if commits else ""
    return (
        f"Accepted evidence returned: {', '.join(identifiers)}{at}, held because the project's "
        "checks found that work fails; record it again at the fix."
    )


async def verdict_note(session: AsyncSession, reviews: Sequence[EvidenceReview]) -> Optional[str]:
    """What a verdict decided, piece by piece, for the task's history; None when it decided none.

    A rejected piece is named with its own reason; held and accepted pieces are named together,
    since they share the verdict's reason, which is the task's notes.
    """
    if not reviews:
        return None
    names = dict(
        (
            await session.execute(
                select(RequirementEvidence.id, SpecRequirement.identifier)
                .join(SpecRequirement, SpecRequirement.id == RequirementEvidence.requirement_id)
                .where(RequirementEvidence.id.in_([review.evidence_id for review in reviews]))
            )
        ).all()
    )

    def name(review: EvidenceReview) -> str:
        return names.get(review.evidence_id) or review.evidence_id

    def together(decision: str) -> List[str]:
        return sorted(
            {name(review) for review in reviews if review.decision == decision}, key=natural_key
        )

    parts = [
        f"{name(review)} rejected: {review.reason}"
        for review in sorted(reviews, key=lambda review: natural_key(name(review)))
        if review.decision == REJECTED
    ]
    if together(HELD):
        parts.append(
            f"{', '.join(together(HELD))} held (not named as failing; recorded again at the "
            "next commit)"
        )
    if together(ACCEPTED):
        parts.append(f"{', '.join(together(ACCEPTED))} accepted")
    return "Evidence: " + "; ".join(parts) + "."


async def reviews_for(session: AsyncSession, evidence_id: str) -> List[EvidenceReview]:
    result = await session.execute(
        select(EvidenceReview)
        .where(EvidenceReview.evidence_id == evidence_id)
        .order_by(EvidenceReview.sequence)
    )
    return list(result.scalars().all())


@dataclass
class EarlierCommit:
    """A commit an *earlier* piece of evidence for the same task named."""

    commit_sha: str
    evidence_id: str
    produced_at: datetime


@dataclass
class ReviewTarget:
    """Which commit a review turn is about, or why there is not one.

    A result rather than a raised exception, deliberately (task 2.2). "This task cannot be reviewed
    yet" is an ordinary answer that the caller renders to an operator, not a fault — and a refusal
    carrying its own reason cannot be caught and discarded by a generic handler on the way out.
    """

    commit_sha: Optional[str] = None
    evidence_id: Optional[str] = None
    branch: Optional[str] = None
    #: Distinct commits named by earlier evidence for the same task, oldest first. Design D5: the
    #: reviewer is *told* the work moved rather than silently handed the newest commit — one that
    #: knows can ask why, and one that does not cannot.
    earlier_commits: List[EarlierCommit] = None  # type: ignore[assignment]
    refusal: Optional[str] = None
    #: Whether a refusal is the want of evidence, which only its author can supply, rather than of
    #: a branch: the two have different remedies, and a firing names the one that applies.
    evidence_would_resolve: bool = False

    def __post_init__(self) -> None:
        if self.earlier_commits is None:
            self.earlier_commits = []

    @property
    def resolved(self) -> bool:
        return self.commit_sha is not None


async def commit_for_task_review(session: AsyncSession, task_id: str) -> ReviewTarget:
    """The commit to check out to review *task_id*, per design D5.

    **The most recent evidence wins.** A task can carry several evidence rows naming different
    commits — observed live, `ev-42cad5d2` and `ev-5d0273ad` on the same task — so this needs a rule
    rather than an assumption.

    Rejected while designing this: the task's latest run snapshot. It is the same commit in the
    ordinary case and a different one whenever a run ended without recording evidence, and in that
    case there is nothing to review anyway.
    """
    result = await session.execute(
        select(RequirementEvidence, EvidenceFootprint)
        .join(EvidenceFootprint, EvidenceFootprint.evidence_id == RequirementEvidence.id)
        .where(RequirementEvidence.task_id == task_id)
        .order_by(RequirementEvidence.produced_at, RequirementEvidence.id)
    )
    rows = list(result.all())

    naming_a_commit = [
        (evidence, footprint)
        for evidence, footprint in rows
        if footprint.commit_sha and footprint.commit_sha.strip()
    ]

    if not naming_a_commit:
        # Two different states, and an operator can act on only one of them, so they are not
        # collapsed into one message.
        if rows:
            reason = (
                f"task {task_id} has recorded evidence, but none of it names a commit — the "
                "project may not be a git repository, so there is no tree to check out for review"
            )
        else:
            reason = (
                f"task {task_id} has no recorded evidence, so there is no commit to review. "
                "Evidence naming a commit is what a review turn is given. Its author records it "
                "with record_evidence from the task's own checkout, so the evidence names the "
                "task's commit, and the review can then be requested again."
            )
        return ReviewTarget(refusal=reason, evidence_would_resolve=True)

    newest_evidence, newest_footprint = naming_a_commit[-1]
    newest_sha = newest_footprint.commit_sha.strip()

    earlier: List[EarlierCommit] = []
    seen = {newest_sha}
    for evidence, footprint in naming_a_commit[:-1]:
        sha = footprint.commit_sha.strip()
        if sha in seen:
            continue
        seen.add(sha)
        earlier.append(
            EarlierCommit(commit_sha=sha, evidence_id=evidence.id, produced_at=evidence.produced_at)
        )

    return ReviewTarget(
        commit_sha=newest_sha,
        evidence_id=newest_evidence.id,
        branch=newest_footprint.branch,
        earlier_commits=earlier,
    )


async def for_requirement(session: AsyncSession, requirement_id: str) -> List[RequirementEvidence]:
    result = await session.execute(
        select(RequirementEvidence)
        .where(RequirementEvidence.requirement_id == requirement_id)
        .order_by(RequirementEvidence.produced_at, RequirementEvidence.id)
    )
    return list(result.scalars().all())


# DEAD (2026-09-20): mark_artifact_removed and artifact_exists (below) have no production caller,
# and as a consequence the API's "artifact_removed" flag is always false.
# Why: `evidence.artifact_removed_at` is written in exactly one place — line 875 inside this
#   function — and the only caller of this function anywhere is
#   hub/tests/test_requirement_evidence.py:423. `artifact_exists` has exactly one reference in
#   the repository, its own definition. The column is read at api/v1/spec.py:1064
#   (`"artifact_removed": evidence.artifact_removed_at is not None`), so that field can never be
#   true for any project. This function also takes `session` only to `del` it (line 874).
# Live equivalent: none — nothing detects that an evidence artifact has vanished.
# Removal: RequirementEvidence.artifact_removed_at (db/models.py:2507) becomes a permanently NULL
#   column — drop both together, or wire this up instead of deleting it.
async def mark_artifact_removed(
    session: AsyncSession, evidence: RequirementEvidence
) -> RequirementEvidence:
    """Note that the artifact is gone. The record stays, and says so.

    Removing an artifact never removes its evidence record: that something was
    verified, by whom, and against which digest is the record; the artifact is
    its attachment.
    """
    del session
    evidence.artifact_removed_at = datetime.now(timezone.utc)
    return evidence


def artifact_exists(workspace: ProjectWorkspace, evidence: RequirementEvidence) -> bool:
    if not evidence.locator:
        return True
    try:
        return workspace.resolve_relative(evidence.locator).exists()
    except Exception:
        return False


# A bound, so that a project with a long evidence history cannot turn one approval into a minutes
# long run of git calls. Distinct commits, not rows — a branch's worth of evidence usually names a
# handful of commits between them.
MAX_REACHABILITY_CHECKS = 200


async def restamp_run_footprints(
    session: AsyncSession,
    *,
    project_id: str,
    run_id: str,
    root: Path,
    commit_sha: Optional[str] = None,
    main_branch: Optional[str] = None,
) -> int:
    """Re-point a finished run's footprints at the commit that actually contains its work.

    An agent records evidence *during* its turn, while its work is still uncommitted, so
    `read_footprint` can only ever name the commit the branch pointed at when the turn started. The
    commit containing the work is made by `worktrees.snapshot_worktree` after the process exits.
    The window is structural — there is no moment at which recording could observe the right sha —
    so the record is corrected once the commit exists.

    Left uncorrected this is worse than a wrong label. On a new project the pre-turn commit is
    usually already on the main line, so the row is written `reachable_from_main=True` and evidence
    for code that does not exist reads as already shipped. `task_integration.integration_targets`
    merges on exactly this field.

    Every row of the run whose task's branch holds the commit is re-pointed (FR-9: a row for
    another task keeps its commit), whatever has since been decided about it. The commit is a
    fact about where the work is, not a judgement about the work; sparing accepted rows would leave
    approval merging a commit that does not contain the work, and would make correctness depend on
    how quickly a reviewer clicked. `EvidenceReview` is append-only and is not touched.

    `commit_sha` of `None` is *not* a reason to skip. `snapshot_worktree` returns `None` when nothing
    was dirty, which happens both when the agent committed its own work mid-turn — where the
    record-time footprint is still stale, because it predates that commit — and when the agent
    changed nothing, where it is already right. So fall back to the checkout's current `HEAD` and let
    the second case fall out through the unchanged-commit guard.

    The footprint is read **once per run**, not once per row: a turn's evidence shares one checkout
    and one commit, and looping `capture_footprint` would spend three git calls per row.
    """
    # Every git read below runs off the loop (`blocking`, D1); the rows are read and written on it.
    target = commit_sha or await blocking.run(_git, root, "rev-parse", "HEAD")
    if not target:
        return 0

    rows = (
        await session.execute(
            select(RequirementEvidence, EvidenceFootprint)
            .outerjoin(
                EvidenceFootprint,
                EvidenceFootprint.evidence_id == RequirementEvidence.id,
            )
            .where(
                RequirementEvidence.project_id == project_id,
                RequirementEvidence.run_id == run_id,
                RequirementEvidence.actor_kind == "agent",
                RequirementEvidence.kind != "operator_signoff",
            )
        )
    ).all()
    if not rows:
        return 0

    # Deliberately a *fresh* answer, and free to be `False`. `refresh_reachability` is upgrade-only
    # because for a fixed commit the answer only travels one way — but this is a different commit,
    # and carrying over its predecessor's `True` is precisely the poison being removed here.
    branch = await blocking.run(_git, root, "rev-parse", "--abbrev-ref", "HEAD") or ""
    if branch in ("", "HEAD"):
        task_id = await task_bound_to_run(session, run_id)
        branch = await blocking.run(
            line_of_work, root, target, task_branch=_task_branch_of(task_id)
        )

    # Read once per run, like the footprint below it, and for the same reason: it is one fact about
    # one run. This is the *final* value — a turn goes on writing after its evidence is recorded, so
    # a row captured mid-turn can name fewer destinations than the run ended with (design D11).
    outside_writes = await outside_writes_for_run(session, run_id)

    def _current(footprint: Optional[EvidenceFootprint]) -> bool:
        return bool(
            footprint is not None
            and footprint.kind == "git"
            and footprint.commit_sha == target
            # ...and it already carries the run's final answer. The commit alone is not enough to
            # skip on: a run that committed its own work mid-turn footprints at the right commit
            # from the start, and would then keep whatever outside-writes record existed when its
            # evidence was recorded rather than the one the run finished with.
            and footprint.outside_workspace_writes == outside_writes
            # ...and it already records what it watches: a row from before that did not is the
            # whole-tree footprint this re-stamp now narrows.
            and footprint.watched_from is not None
        )

    stale = [(evidence, footprint) for evidence, footprint in rows if not _current(footprint)]

    # FR-9: a row is moved only where the final commit is on its own task's branch. A run may
    # record evidence for another task (from a checkout on that task's branch); its final commit is
    # on the run's own branch, and re-pointing that row there would land this run's work as the
    # other task's. A task with no branch (None) is moved as before.
    def _on_own_branches() -> Dict[str, bool]:
        branches = {_task_branch_of(evidence.task_id) for evidence, _ in stale} - {None}
        return {
            name: is_reachable_from(root, target, f"refs/heads/{name}") is not False
            for name in branches
            if name
        }

    on_branch = await blocking.run(_on_own_branches)
    stale = [
        (evidence, footprint)
        for evidence, footprint in stale
        if on_branch.get(_task_branch_of(evidence.task_id) or "", True)
    ]
    if not stale:
        return 0
    locators = list(dict.fromkeys(evidence.locator or "" for evidence, _ in stale))

    def _read() -> Tuple[Optional[bool], Dict[str, Tuple[Dict[str, str], List[str]]]]:
        reachable = (
            is_reachable_from(root, target, main_branch)
            if main_branch
            else is_reachable_from_main(root, target)
        )
        # Read once per run: the tree and rule 3's branch changes are facts about the one commit.
        # What each row watches still depends on its own locator, so that part is per locator.
        tree = tree_entries(root, target) or {}
        changes = branch_paths(root, target, main_branch)
        watched = {
            locator: watched_files(
                root,
                target,
                tree,
                locator=locator,
                main_branch=main_branch,
                branch_changes=changes,
            )
            for locator in locators
        }
        return reachable, watched

    reachable, watched = await blocking.run(_read)

    def taken_for(evidence: RequirementEvidence) -> Footprint:
        entries, watched_from = watched[evidence.locator or ""]
        return Footprint(
            kind="git",
            commit_sha=target,
            branch=branch,
            entries=dict(entries),
            watched_from=list(watched_from),
            reachable_from_main=reachable,
            commit_named=False,
        )

    for evidence, footprint in stale:
        _apply_footprint(
            session, evidence, taken_for(evidence), footprint, outside_writes=outside_writes
        )
    return len(stale)


async def refresh_reachability(
    session: AsyncSession,
    project_id: str,
    root: Path,
    *,
    main_branch: Optional[str] = None,
) -> int:
    """Re-answer "has this reached the main line?" for footprints that did not already say yes.

    `reachable_from_main` is written once, when evidence is recorded — and evidence is recorded
    *before* the work is integrated, so for agent evidence the answer at that moment is always "not
    yet". Without this, a requirement would report as unintegrated permanently, including the
    instant after its work was merged, and the integration fix would read as a regression.

    Only upgrades are interesting, so rows already answering `True` are skipped: work does not leave
    the main line, and re-asking would spend git calls to confirm what cannot have changed.

    Prefers the *configured* branch over the guessed one. They can disagree — a project integrating
    into `develop` has a `main` that `MAIN_BRANCH_NAMES` would find first — and the configured one
    is what integration actually targets.
    """
    rows = (
        (
            await session.execute(
                select(EvidenceFootprint).where(
                    EvidenceFootprint.project_id == project_id,
                    EvidenceFootprint.kind == "git",
                    EvidenceFootprint.commit_sha.is_not(None),
                    EvidenceFootprint.reachable_from_main.is_not(True),
                )
            )
        )
        .scalars()
        .all()
    )

    # Which commits are asked, and which rows are reached, exactly as when each was asked in turn:
    # distinct commits in row order, stopping at the row that would be the bound's first excess.
    asked: List[str] = []
    reached: List[EvidenceFootprint] = []
    for row in rows:
        commit = row.commit_sha or ""
        if not commit:
            continue
        if commit not in asked:
            if len(asked) >= MAX_REACHABILITY_CHECKS:
                break
            asked.append(commit)
        reached.append(row)
    if not asked:
        return 0

    def _answer() -> Dict[str, Optional[bool]]:
        return {
            commit: (
                is_reachable_from(root, commit, main_branch)
                if main_branch
                else is_reachable_from_main(root, commit)
            )
            for commit in asked
        }

    # The git off the loop, in one hop (`blocking`, D1); the rows are updated on it.
    answers = await blocking.run(_answer)
    updated = 0
    for row in reached:
        answer = answers[row.commit_sha or ""]
        if answer is not None and answer != row.reachable_from_main:
            row.reachable_from_main = answer
            updated += 1
    return updated


def _merge_into(root: Path, commit: str, main: str) -> Optional[str]:
    """The commit on *main*'s first-parent chain that brought *commit* in, or None if it never did.

    *commit* itself when it is on that chain (a fast-forward or a commit made on the main line);
    otherwise the oldest first-parent commit descending from it, which is the merge.
    """
    if is_reachable_from(root, commit, main) is not True:
        return None
    first_parent = (_git(root, "rev-list", "--first-parent", main) or "").split()
    if commit in first_parent:
        return commit
    path = _git(root, "rev-list", "--first-parent", "--ancestry-path", f"{commit}..{main}") or ""
    chain = path.split()
    return chain[-1] if chain else None


async def backfill_legacy_footprints(
    session: AsyncSession,
    project_id: str,
    root: Path,
    *,
    main_branch: Optional[str] = None,
) -> int:
    """Rebuild accepted footprints recorded before footprints said what they watch (D6).

    `drift-watches-the-files-its-evidence-is-about`, operator decision `drift-legacy-backfill`. Such
    a row's `entries` are a whole tree and its `watched_from` is NULL, so it is not scanned. Where its
    commit's merge into the main line can be found, it watches what its locator names at that commit
    (`["locator"]`), or else the files that merge brought in (`["merge"]`). A row whose merge is not
    found stays NULL -- listed as recorded before watching -- and is tried again at the next scan,
    when a later merge may have brought it in. Called by Scan for drift, the operator's own act; a
    restart or a migration never rewrites a footprint.
    """
    main = await blocking.run(_main_ref, root, main_branch)
    if main is None:
        return 0
    rows = (
        await session.execute(
            select(RequirementEvidence, EvidenceFootprint)
            .join(EvidenceFootprint, EvidenceFootprint.evidence_id == RequirementEvidence.id)
            .where(
                RequirementEvidence.project_id == project_id,
                RequirementEvidence.review_state == ACCEPTED,
                EvidenceFootprint.kind == "git",
                EvidenceFootprint.commit_sha.is_not(None),
            )
        )
    ).all()
    # Filtered here, not in SQL: a JSON column holds "nothing" as SQL NULL (a row the migration
    # added the column to) or as JSON `null` (an ORM write of None), and both load as None.
    legacy = [
        (evidence, footprint) for evidence, footprint in rows if footprint.watched_from is None
    ]
    asked = [(evidence.locator or "", footprint.commit_sha or "") for evidence, footprint in legacy]

    def _rebuild() -> List[Optional[Tuple[Dict[str, str], List[str]]]]:
        # F525 (operator, option d): a row rebuilt from its merge watches from *today's* main, so
        # the first scan does not ask about every file the merge brought in that anyone touched
        # since -- on the trial Hub that was 19 of 28 rows, mostly ledgers and logs. A row rebuilt
        # from its locator keeps the commit it was verified at: the file it names changing since is
        # a real question.
        main_tree = tree_entries(root, main) or {}
        answers: List[Optional[Tuple[Dict[str, str], List[str]]]] = []
        for locator, commit in asked:
            tree = tree_entries(root, commit)
            if not tree:
                answers.append(None)
                continue
            chosen = _locator_paths(locator, tree)
            if chosen:
                answers.append(({path: tree[path] for path in chosen}, ["locator"]))
                continue
            merge = _merge_into(root, commit, main)
            if merge is None:
                answers.append(None)
                continue
            changed = [path for path in _commit_paths(root, merge) if path in main_tree]
            answers.append(({path: main_tree[path] for path in changed}, ["merge"]))
        return answers

    # Every git read off the loop, in one hop (`blocking`, D1); the rows are written on it.
    rebuilt = await blocking.run(_rebuild) if asked else []
    updated = 0
    for (_evidence, footprint), answer in zip(legacy, rebuilt, strict=True):
        if answer is None:
            continue
        entries, watched_from = answer
        if not entries:
            continue
        footprint.entries = entries
        footprint.watched_from = watched_from
        updated += 1
    return updated


# ---------------------------------------------------------------------------
# Drift
# ---------------------------------------------------------------------------


def _changed(baseline: Dict[str, str], observed: Dict[str, str]) -> Dict[str, Any]:
    """Which of the footprinted paths no longer look the way they did."""
    moved = {
        path: {"was": fingerprint, "now": observed.get(path)}
        for path, fingerprint in (baseline or {}).items()
        if observed.get(path) != fingerprint
    }
    return moved


async def detect_drift(
    session: AsyncSession,
    project_id: str,
    workspace: ProjectWorkspace,
    *,
    main_branch: Optional[str] = None,
) -> List[RequirementDrift]:
    """Raise a candidate wherever a footprint's files moved and the requirement did not.

    Nothing here writes to a specification document, and there is no code path
    from this function to one. Overlap between a footprint and a later change is
    a signal, not proof — which is why the outcome is a question for a person
    rather than a state the requirement acquires by itself.

    **Each footprint is compared against the line of work it names**, not against one fixed
    location. Comparing an agent's footprint against the project's main line would report every file
    that agent added as a change, making every demonstrated requirement a candidate at once. That
    the work is not on the main line is already reported as an integration answer, and raising it
    again here would ask the operator the same question in two vocabularies — the thing this
    function already refuses to do for rewordings.

    **Once the work has reached the main line, it is compared against the main line**
    (`drift-watches-the-files-its-evidence-is-about` D3, F217). A footprint watches only the files
    its evidence is about, so comparing a merged one against `main` no longer reports everything
    anyone else merged; before that change this kept watching the agent's branch after the merge and
    never noticed a later change on `main`. The basis flips at most once, one way, for one baseline
    (`refresh_reachability` only upgrades), and an open candidate is skipped before any comparison.

    A footprint that watches nothing (`watched_from` `[]`) or was recorded before footprints said
    what they watch (NULL) is not scanned; `GET /spec/drift` lists it as unwatched instead.
    """
    # One read per distinct ref. Also fixes a latent bug: a single observation used to be applied to
    # both footprint kinds, so a `paths` footprint in a project that later became a repository was
    # compared against git blob ids.
    trees: Dict[str, Optional[Dict[str, str]]] = {}
    main_ref = await blocking.run(_main_ref, workspace.root, main_branch)

    rows = (
        await session.execute(
            select(RequirementEvidence, EvidenceFootprint, SpecRequirement)
            .join(EvidenceFootprint, EvidenceFootprint.evidence_id == RequirementEvidence.id)
            .join(SpecRequirement, SpecRequirement.id == RequirementEvidence.requirement_id)
            .where(
                RequirementEvidence.project_id == project_id,
                RequirementEvidence.review_state == ACCEPTED,
            )
        )
    ).all()

    open_candidates = {
        row.evidence_id
        for row in (
            await session.execute(
                select(RequirementDrift).where(
                    RequirementDrift.project_id == project_id,
                    RequirementDrift.state == "candidate",
                )
            )
        )
        .scalars()
        .all()
    }

    # Which rows are scanned, and against what, is decided here on the loop; every tree and hash
    # they need is read in one hop off it (`blocking`, D1); the comparison runs below, as before.
    scanned: List[Tuple[Any, Any, Any, Optional[str], Optional[Tuple[str, ...]]]] = []
    for evidence, footprint, requirement in rows:
        if evidence.id in open_candidates:
            continue
        # A reworded requirement is not drift: the specification moved, which is
        # already reported as stale evidence, and calling it drift as well would
        # ask the operator the same question twice in two vocabularies.
        if evidence.digest != requirement.digest:
            continue
        if not footprint.watched_from:
            # NULL (recorded before watching) or [] (names no file): listed, never scanned.
            continue

        if footprint.kind == "git":
            if footprint.reachable_from_main is True:
                # The work is on the main line: compare there, whatever `branch` says (D3). Unknown
                # main line is not drift.
                if main_ref is None:
                    continue
                ref = main_ref
            else:
                ref = footprint.branch or ""
                # A footprint taken on a detached HEAD names no line of work to re-read. Unknown is
                # not drift, so it raises nothing rather than guessing at a branch.
                if not ref or ref == "HEAD":
                    continue
            scanned.append((evidence, footprint, requirement, ref, None))
        else:
            # Only the watched paths are hashed; a missing one is absent and so reads as moved.
            scanned.append(
                (evidence, footprint, requirement, None, tuple((footprint.entries or {}).keys()))
            )

    refs = list(dict.fromkeys(ref for _, _, _, ref, _ in scanned if ref is not None))
    hashed = [paths for _, _, _, ref, paths in scanned if ref is None]

    def _observe() -> Tuple[Dict[str, Optional[Dict[str, str]]], List[Dict[str, str]]]:
        return (
            {ref: tree_entries(workspace.root, ref) for ref in refs},
            [hash_paths(workspace.root, paths) for paths in hashed],
        )

    if scanned:
        trees, observed_paths = await blocking.run(_observe)
    else:
        observed_paths = []
    hashes = iter(observed_paths)

    raised: List[RequirementDrift] = []
    for evidence, footprint, requirement, ref, _paths in scanned:
        if ref is not None:
            observed = trees[ref]
            # The branch is gone — released, deleted, or never pushed anywhere this checkout can
            # see. Being unable to tell is not evidence that anything moved.
            if observed is None:
                continue
        else:
            observed = next(hashes)

        moved = _changed(footprint.entries or {}, observed)
        if not moved:
            continue

        already = await _resolved_for(session, evidence.id)
        if already is not None and already.resolved_fingerprint == moved:
            continue

        candidate = RequirementDrift(
            id=f"drift-{short_id()}",
            project_id=project_id,
            requirement_id=requirement.id,
            evidence_id=evidence.id,
            state="candidate",
            baseline=footprint.entries or {},
            observed=moved,
            digest=requirement.digest,
        )
        session.add(candidate)
        raised.append(candidate)

    return raised


async def _resolved_for(session: AsyncSession, evidence_id: str) -> Optional[RequirementDrift]:
    result = await session.execute(
        select(RequirementDrift)
        .where(RequirementDrift.evidence_id == evidence_id, RequirementDrift.state == "resolved")
        .order_by(RequirementDrift.resolved_at.desc())
    )
    return result.scalars().first()


async def resolve_drift(
    session: AsyncSession,
    candidate: RequirementDrift,
    *,
    resolution: str,
    actor: Actor,
) -> RequirementDrift:
    """The operator's answer, recorded with what was current when they gave it.

    Recording the digest and fingerprint at resolution is what stops the same
    change being reported twice — and a resolution that did not would make the
    feature a nuisance within a day.

    **Answered once** (`drift-is-scanned-and-answered-on-the-document` D4, F430): a second answer is
    refused 409 rather than overwriting the first. **Only "no change required" stores a
    fingerprint.** *Code corrected* (D8, F436) claims the code went back, so if the change is still
    there the next scan asks again. *Specification updated* (F730 item 1) claims a rewording, and a
    reworded requirement is skipped by the scan already (its evidence's digest no longer matches);
    storing the fingerprint as well let the answer silence the drift with nothing reworded. "This
    change is fine" alone must stay silent on the same change.
    """
    if actor.kind != "operator":
        raise EvidenceRefusedError(
            "whether a specification or an implementation was wrong is the operator's judgement",
            code="resolution_is_the_operators",
        )
    if resolution not in (
        "specification_updated",
        "implementation_corrected",
        "no_change_required",
    ):
        raise EvidenceRefusedError(
            f"unknown resolution {resolution!r}: answer with specification_updated (the "
            "specification was wrong and has been reworded), implementation_corrected (the code "
            "went back), or no_change_required (the change is fine)",
            code="unknown_resolution",
        )
    if candidate.state != "candidate":
        raise EvidenceRefusedError(
            f"this candidate was already answered: {candidate.resolution}, by "
            f"{candidate.resolved_by or 'the operator'}",
            code="drift_not_open",
            http_status=409,
        )

    requirement = await session.get(SpecRequirement, candidate.requirement_id)
    candidate.state = "resolved"
    candidate.resolution = resolution
    candidate.resolved_by = actor.name or "operator"
    candidate.resolved_at = datetime.now(timezone.utc)
    candidate.resolved_digest = requirement.digest if requirement else candidate.digest
    candidate.resolved_fingerprint = (
        candidate.observed if resolution == "no_change_required" else None
    )
    return candidate


async def open_drift_for(session: AsyncSession, requirement_ids: Sequence[str]) -> set:
    if not requirement_ids:
        return set()
    result = await session.execute(
        select(RequirementDrift.requirement_id).where(
            RequirementDrift.requirement_id.in_(list(requirement_ids)),
            RequirementDrift.state == "candidate",
        )
    )
    return set(result.scalars().all())
