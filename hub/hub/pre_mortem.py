"""The manager's pre-mortem: a fresh reader assumes a drafted change shipped and failed, and says how.

`the-spec-journey-spends-the-operator-s-attention-only-on-their-decisions` (FR-11, D7). Modelled on
`build_retrospective.py`: one firing reads the document's drafted requirements and criteria, spawns
the manager's model once (with the Read tool in the project's directory where its CLI can read, so
it reads the code the change touches), and keeps what it answered as `findings` on one
`manager_job_fired` event -- **no table and no migration**: a job with no row is off, and
`list_for_document` reads a document's firings, newest first.

It fires when the operator presses Run a pre-mortem (`request`, only while the job is on with a
runner) and, while the job is on with automatic firing, when a save or step move leaves a change document
holding criteria at a step after its journey's criteria step (`fire_after_commit`, staged by
`spec_journey.stage_pre_mortem` and run after the transaction commits; at most three automatic
firings per document). One runs per document at a time. The findings reach the document's author in its
next turn on the document (`briefing_lines`), which fixes what it can and asks the operator the rest.

`the-spec-process-uses-what-the-hub-already-knows` (FR-3 to FR-6): the automatic firing happens only
while the document has no completed firing (written or empty; a failed one does not count), so a
later one is the operator's button. The author (`spec_amendments.authors`) answers the newest written
firing's findings, one or every unanswered one at once, each with a note (`answer`). An answer is an
appended `pre_mortem_answered` event naming its firing -- still no table -- so findings are read with
their answers (`list_for_document`), the briefing lists only the unanswered ones, and the document
check reports them as the `pre_mortem_unanswered` gap (`unanswered`).

`the-pre-mortem-is-grounded-in-this-project-s-past-failures` (FR-1, FR-5, FR-6, FR-11): two
passes, each firing recording its `pass`. The requirements pass is staged once the document stands
past its criteria step, as before; the build pass once it stands at its tasks step or later with a
task declaring files. Each pass fires on its own until one of its firings completes, at most three
automatic attempts each, and the button names the pass it runs. The newest written firing *of each
pass* is the one to answer, so the passes add up in the answers, the gap and the briefing. A firing
recorded before the passes has no `pass` and reads as the requirements pass.

The same change (FR-2, FR-3, FR-4, FR-13): each pass has its own prompt -- failure kinds 1, 2, 3, 5
and 6 for the requirements pass, 4 and 7 for the build pass -- and is given the project's matching
history (`pre_mortem_history`). The build pass is given the requirements pass's findings with their
answers too, and told not to repeat them. A finding marked `from_history` keeps the mark only when it
cites a lesson or transition id the firing was given.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import BaseModel, Field
from sqlalchemy import event, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from . import manager, pre_mortem_history, project_workspace, spec_documents
from .db.engine import async_session_factory
from .db.models import EventLog, Runner, SpecDocument, SpecRequirement
from .event_log_lookups import answer_document, fired_document, fired_job, is_event
from .runner_adapters import get_adapter
from .worker import WorkerResult, run_worker

logger = logging.getLogger(__name__)

JOB = manager.PRE_MORTEM
REQUESTED = "requested"
CRITERIA_WRITTEN = "criteria_written"
TASKS_WRITTEN = "tasks_written"
#: The two passes, in the order they are written and listed (FR-1).
REQUIREMENTS = "requirements"
BUILD = "build"
PASSES = (REQUIREMENTS, BUILD)
#: The trigger of each pass's automatic firing.
AUTOMATIC_TRIGGER = {REQUIREMENTS: CRITERIA_WRITTEN, BUILD: TASKS_WRITTEN}
PROMPT_VERSIONS = {REQUIREMENTS: "pre-mortem-requirements-1", BUILD: "pre-mortem-build-1"}
PASS_TITLES = {REQUIREMENTS: "Requirements pass", BUILD: "Build pass"}
TIMEOUT_SECONDS = 15 * 60
HEADING = "### Pre-mortem findings"
ANSWER_EVENT = "pre_mortem_answered"
#: The outcomes that count as the document's one automatic pre-mortem: the firing completed.
COMPLETED = ("written", "empty")
NOTE_CHARS = 4000
#: Automatic firings a document gets in all, failed and no-runner ones included (D4).
AUTOMATIC_CAP = 3
#: The failure kinds the reading names, 1 to 7; a finding's kind outside them is stored as none.
KINDS = range(1, 8)

#: The steps that write a change document's acceptance criteria: leaving one fires the job.
#: Named here, not imported, because `spec_journey` imports this module lazily inside `set_step`.
CRITERIA_STEPS = ("acceptance", "requirements-and-acceptance")


class Finding(BaseModel):
    kind: Any = Field(default=None, description="One of the failure kinds, 1 to 7, or null.")
    story: str = Field(description="How the shipped change failed, told as what happened.")
    requirement: Optional[str] = Field(
        default=None, description="The FR-n identifier of the requirement it breaks, or null."
    )
    cites: List[str] = Field(
        default_factory=list,
        description="What the story rests on: file:line, a criterion key, a requirement.",
    )
    from_history: bool = Field(
        default=False,
        description="Whether it rests on a given lesson or send-back, whose id it cites.",
    )


class PreMortemAnswer(BaseModel):
    findings: List[Finding] = Field(default_factory=list)


class AnswerRefusedError(Exception):
    """Why an answer is not recorded, with the status and code the answer route refuses it with.
    Nothing is written when it is raised; `newest` names the firing that is answerable now."""

    def __init__(
        self, reason: str, *, code: str, status: int = 422, newest: Optional[str] = None
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code
        self.status = status
        self.newest = newest

    def detail(self) -> Dict[str, Any]:
        detail: Dict[str, Any] = {"message": self.reason, "code": self.code}
        if self.newest is not None:
            detail["newest"] = self.newest
        return detail


class CannotRunError(Exception):
    """Why no pre-mortem starts now, with the status the run route answers."""

    def __init__(
        self,
        reason: str,
        *,
        status: int = 409,
        no_runner: bool = False,
        code: Optional[str] = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.no_runner = no_runner
        self.code = code


def pass_of(data: Optional[Dict[str, Any]]) -> str:
    """A firing's pass; one recorded before the passes has none and reads as the requirements pass."""
    value = (data or {}).get("pass")
    return value if value in PASSES else REQUIREMENTS


def declares_files(payload: Optional[Dict[str, Any]]) -> bool:
    """Whether one of the document's tasks declares a non-empty files list: what a build pass needs
    to look at (FR-1, FR-6)."""
    return any(
        isinstance(task, dict) and any(str(path).strip() for path in task.get("files") or [])
        for task in (payload or {}).get("tasks") or []
    )


#: What both passes are told first: the pre-mortem's frame.
_FRAME = (
    "You are running a pre-mortem on a drafted change specification. Assume the change was built "
    "exactly as the requirements and acceptance criteria below say, shipped, and failed: it did "
    "not do what the operator needed, broke existing behaviour, or passed its checks while the "
    "behaviour could not fire in production. Write down how it failed.\n\n"
    "Read the code the change touches before you write: you may open files in the project with "
    "the Read tool, and the document's design names where to start. Each story is one concrete "
    "way it failed -- a requirement that misses a case, a criterion that passes for the wrong "
    "reason, a conflict with behaviour that exists today, a seam between two features nobody "
    "checks. Name the requirement it breaks by its FR identifier where there is one, and cite "
    "what the story rests on (file:line, a criterion key). Prefer the three to six most likely "
    "failures to a long list; leave findings empty if you honestly find none.\n\n"
)

#: How both passes read the project's history and mark a finding drawn from it (FR-4).
_HISTORY = (
    "Below the document, `history` holds what has gone wrong in this project before: `lessons` "
    "(each with its id, the rule and why it was learned) and, in the build pass, `send_backs` "
    "(work a reviewer sent back, each with its transition id, task, reason class, fault side, "
    "reason, and what it matched here). Read them first: a failure this project has already had "
    "is more likely than one imagined. A finding that rests on one of them sets `from_history` "
    "true and names its id -- the lesson id (`src-...`) or the transition id -- in `cites`; a "
    "finding that rests on none sets `from_history` false. Never cite an id not given below.\n\n"
)

#: The requirements pass: the tasks are not written yet, so the kinds about tasks are left out.
_REQUIREMENTS_KINDS = (
    "This is the requirements pass: the tasks are not written yet, so look at the requirements "
    "and their criteria. Check the document against these known failure kinds, and name on each "
    "finding the kind it is (its number) or null when it is none of them:\n"
    "1. A requirement that several surfaces or views must agree on, with no statement of how "
    "each learns of a change.\n"
    "2. A drive or end-to-end check that does not say where it runs, what happens when it "
    "cannot run, any stage it must observe, or the minimum duration it can be sampled at.\n"
    "3. A new argument, field or name that agents or callers use, which the document does not "
    "name.\n"
    "5. Existing behaviour the change replaces or overrides, not named, with the tests and "
    "guidance that depend on it.\n"
    "6. A check run before the build and one run after it, not told apart.\n\n"
)

#: The build pass: the tasks' kinds, and the requirements pass's findings not to repeat (FR-13).
_BUILD_KINDS = (
    "This is the build pass: the document's tasks are given below it, each with the files it will "
    "edit. Look at how the tasks could fail the requirements -- a file a change needs that no "
    "task names, two tasks editing the same wording with no owner, a task that drops what a "
    "requirement asks. Check the tasks against these known failure kinds, and name on each "
    "finding the kind it is (its number) or null when it is none of them:\n"
    "4. The files that must change with a new argument or tool (its description, fixtures, "
    "snapshots), not named.\n"
    "7. Two tasks that change the same wording, with no task named as its owner.\n\n"
    "`first_pass` holds the findings of this document's requirements pass, each with its `cite` "
    "(`<firing id>#<number>`) and, where the author answered it, the `answer` saying what they "
    "did. Do not repeat them. Raise a finding about one only where the tasks contradict or drop "
    "what its answer says was done, and then put its `cite` in your finding's `cites`.\n\n"
)

_REPLY = (
    'Reply with one JSON object only: {"findings": [{"kind": <number> or null, "story": str, '
    '"requirement": "FR-n" or null, "cites": [str], "from_history": true or false}]}.\n\n'
    "The document:\n\n"
)


def prompt_for(pass_: str, given: Dict[str, Any]) -> str:
    """What each pass's reader is told, then what it reads (FR-2, FR-3, FR-13)."""
    kinds = _REQUIREMENTS_KINDS if pass_ == REQUIREMENTS else _BUILD_KINDS
    return _FRAME + kinds + _HISTORY + _REPLY + json.dumps(given, indent=2)


@dataclass(frozen=True)
class Plan:
    project_id: str
    document_id: str
    document_path: str
    runner_id: str
    cli: str
    model: Optional[str]
    pass_: str = REQUIREMENTS


def subject_of(plan: Plan) -> Dict[str, Any]:
    return {"document": plan.document_id, "path": plan.document_path}


async def find_document(db: AsyncSession, project_id: str, path: str) -> Optional[SpecDocument]:
    return (
        (
            await db.execute(
                select(SpecDocument).where(
                    SpecDocument.project_id == project_id,
                    or_(SpecDocument.path == path, SpecDocument.id == path),
                )
            )
        )
        .scalars()
        .first()
    )


async def gate(db: AsyncSession, project_id: str, trigger: str) -> Tuple[Any, Runner]:
    """The job's row and runner if a firing for *trigger* may go ahead, else `CannotRunError`.

    Both the button and the automatic firing need the job on with a runner (the contract's 409
    when it is off); the automatic one also needs its mode to be automatic."""
    job = await manager.get_job_row(db, project_id, JOB)
    if job is None or not job.enabled:
        raise CannotRunError(
            "The Pre-mortem job is off. Switch it on under Project settings → Manager."
        )
    if trigger != REQUESTED and not job.automatic:
        raise CannotRunError("The Pre-mortem job fires only on the button.")
    runner = await db.get(Runner, job.runner_id) if job.runner_id else None
    if runner is None or runner.project_id != project_id:
        raise CannotRunError(
            "The Pre-mortem job has no runner. Choose one under Project settings → Manager.",
            no_runner=True,
        )
    return job, runner


def _plan(document: SpecDocument, job: Any, runner: Runner, pass_: str = REQUIREMENTS) -> Plan:
    return Plan(
        project_id=document.project_id,
        document_id=document.id,
        document_path=document.path,
        runner_id=runner.id,
        cli=runner.cli,
        model=job.model or runner.model,
        pass_=pass_,
    )


async def _identifiers(db: AsyncSession, project_id: str, document_id: str) -> Dict[str, str]:
    """The document's active requirements, key to minted identifier."""
    rows = (
        await db.execute(
            select(SpecRequirement.key, SpecRequirement.identifier).where(
                SpecRequirement.project_id == project_id,
                SpecRequirement.document_id == document_id,
                SpecRequirement.state == "active",
            )
        )
    ).all()
    return dict(rows)


def document_input(payload: Dict[str, Any], identifiers: Dict[str, str]) -> Dict[str, Any]:
    """What the reader is given: the drafted document, each requirement under its identifier and
    each criterion under the requirement it checks."""
    criteria: Dict[str, List[Dict[str, Any]]] = {}
    for criterion in payload.get("acceptance_criteria") or []:
        criteria.setdefault(criterion.get("requirement") or "", []).append(
            {
                name: criterion.get(name)
                for name in ("key", "given", "when", "then", "how_to_check", "checked_by")
                if criterion.get(name)
            }
        )
    return {
        "title": payload.get("title"),
        "summary": payload.get("summary"),
        "problem": payload.get("problem"),
        "scope": payload.get("scope"),
        "design": payload.get("design"),
        "requirements": [
            {
                "identifier": identifiers.get(requirement.get("key", "")),
                "key": requirement.get("key"),
                "modal": requirement.get("modal"),
                "statement": requirement.get("statement"),
                "criteria": criteria.get(requirement.get("key", ""), []),
            }
            for requirement in payload.get("requirements") or []
        ],
    }


def tasks_input(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The document's tasks as the build pass reads them."""
    return [
        {name: task.get(name) for name in ("key", "title", "files", "depends_on", "requirements")}
        for task in payload.get("tasks") or []
        if isinstance(task, dict)
    ]


def pass_input(
    pass_: str,
    payload: Dict[str, Any],
    identifiers: Dict[str, str],
    history: Optional[Dict[str, Any]] = None,
    first_pass: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """What *pass_* is given: the drafted document and the project's matching `history`
    (`pre_mortem_history.assemble`), and for the build pass its tasks and the requirements pass's
    findings with their answers (`first_pass`, FR-13)."""
    given = document_input(payload, identifiers)
    if pass_ == BUILD:
        given["tasks"] = tasks_input(payload)
        given["first_pass"] = first_pass
    given["history"] = history or {"lessons": []}
    return given


async def first_pass_input(
    db: AsyncSession, project_id: str, document_id: str
) -> Optional[Dict[str, Any]]:
    """Every finding of the document's newest written requirements-pass firing, each with its
    number, its `cite` (`<firing id>#<number>`) and the author's answer note or null; None with no
    such firing (FR-13)."""
    latest = _newest_written(await _events(db, project_id, document_id), REQUIREMENTS)
    if latest is None:
        return None
    given = (await answers_by_firing(db, project_id, document_id)).get(latest.id, {})
    return {
        "firing": latest.id,
        "findings": [
            {
                "number": number,
                "cite": f"{latest.id}#{number}",
                "kind": finding.get("kind"),
                "requirement": finding.get("requirement"),
                "story": finding.get("story"),
                "answer": (given.get(number) or {}).get("note"),
            }
            for number, finding in enumerate(latest.data.get("findings") or [], start=1)
        ],
    }


def _kind(value: Any) -> Optional[int]:
    """A finding's kind as an integer 1 to 7, or None for anything else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    return value if isinstance(value, int) and value in KINDS else None


def _cites_given(cites: List[str], given: Set[str]) -> bool:
    """Whether one of *cites* names one of the *given* ids, alone or as a word in it."""
    return any(given.intersection(re.findall(r"[\w-]+", cite)) for cite in cites)


def kept_findings(
    answer: PreMortemAnswer,
    identifiers: Dict[str, str],
    given: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """The findings with a story, each naming a requirement only by one of the document's
    identifiers (a key is turned into its identifier; anything else is dropped to null). A finding
    keeps `from_history` only when one of its cites names a lesson or transition id in *given*,
    the ids the firing was given; otherwise it is kept unmarked (FR-4)."""
    known = set(identifiers.values())
    given = given or set()
    kept = []
    for finding in answer.findings:
        story = finding.story.strip()
        if not story:
            continue
        requirement = finding.requirement
        if requirement not in known:
            requirement = identifiers.get(requirement or "")
        cites = [cite.strip() for cite in finding.cites if cite and cite.strip()]
        kept.append(
            {
                "kind": _kind(finding.kind),
                "story": story,
                "requirement": requirement,
                "cites": cites,
                "from_history": finding.from_history is True and _cites_given(cites, given),
            }
        )
    return kept


@dataclass
class _Reading:
    payload: Optional[Dict[str, Any]]
    identifiers: Dict[str, str]
    root: Optional[str]
    history: Optional[Dict[str, Any]] = None
    first_pass: Optional[Dict[str, Any]] = None


async def _read(plan: Plan) -> _Reading:
    """The document's payload, its identifiers, the project's root and what the pass is given of
    the project's history, read in one session."""
    async with async_session_factory() as db:
        identifiers = await _identifiers(db, plan.project_id, plan.document_id)
        workspace = await project_workspace.resolve_project_workspace(db, plan.project_id)
        payload = spec_documents.read_payload(workspace, plan.document_path)
        reading = _Reading(payload, identifiers, str(workspace.root))
        if payload:
            reading.history = await pre_mortem_history.assemble(
                db, plan.project_id, plan.document_id, payload, plan.pass_ == BUILD
            )
            if plan.pass_ == BUILD:
                reading.first_pass = await first_pass_input(db, plan.project_id, plan.document_id)
    return reading


async def _ask(plan: Plan, trigger: str, prompt: str, root: Optional[str]) -> WorkerResult:
    adapter = get_adapter(plan.cli)
    reading = bool(root) and adapter is not None and adapter.one_shot_reads_files
    return await run_worker(
        project_id=plan.project_id,
        kind=JOB,
        prompt=prompt,
        prompt_version=PROMPT_VERSIONS[plan.pass_],
        output_model=PreMortemAnswer,
        cli=plan.cli,
        model=plan.model,
        runner_id=plan.runner_id,
        timeout_seconds=TIMEOUT_SECONDS,
        cwd=root if reading else None,
        reading=reading,
        initiator="operator" if trigger == REQUESTED else "autonomous",
    )


async def run(plan: Plan, *, trigger: str) -> str:
    """One firing: read the document, spawn the model, keep its findings and record the firing.
    Answers the outcome."""
    reading = await _read(plan)
    result: Optional[WorkerResult] = None
    findings: List[Dict[str, Any]] = []
    if not reading.payload:
        outcome, detail = "failed", "The document's file has no readable payload."
    else:
        given = pass_input(
            plan.pass_,
            reading.payload,
            reading.identifiers,
            reading.history,
            reading.first_pass,
        )
        result = await _ask(plan, trigger, prompt_for(plan.pass_, given), reading.root)
        if not result.ok or not isinstance(result.parsed, PreMortemAnswer):
            outcome, detail = "failed", str(result.error or result.outcome)
        else:
            findings = kept_findings(
                result.parsed, reading.identifiers, pre_mortem_history.given_ids(reading.history)
            )
            if findings:
                outcome = "written"
                detail = f"Found {len(findings)} ways the change could fail."
            else:
                outcome, detail = "empty", "The reader found no way the change fails."
    async with async_session_factory() as db:
        await manager.record_firing(
            db,
            plan.project_id,
            job=JOB,
            trigger=trigger,
            subject=subject_of(plan),
            runner_id=plan.runner_id,
            cli=plan.cli,
            model=plan.model,
            outcome=outcome,
            detail=detail,
            duration_ms=(result.duration_ms or 0) if result is not None else 0,
            usage=manager.usage_record(result.usage) if result is not None else None,
            answer=manager.answer_record(result) if result is not None else None,
            extra=_extra(plan, findings),
        )
    return outcome


def _extra(plan: Plan, findings: List[Dict[str, Any]]) -> Dict[str, Any]:
    """What a pre-mortem keeps on its firing beside the standard fields (FR-11): its findings, its
    prompt's version and its pass."""
    return {"findings": findings, "prompt_version": PROMPT_VERSIONS[plan.pass_], "pass": plan.pass_}


#: Passes with a firing under way, by (project, document, pass): one Hub process owns its firings.
_running: Set[Tuple[str, str, str]] = set()
_in_flight: set = set()


def _spawn(work: Any) -> None:
    task = asyncio.get_running_loop().create_task(work)
    _in_flight.add(task)
    task.add_done_callback(_in_flight.discard)


async def _run_claimed(plan: Plan, trigger: str) -> None:
    """A firing that holds its document's claim, and gives it up however it ends. It is one run,
    announced when it starts and ended with a record however it ends (`manager.manager_run`)."""
    try:
        async with manager.manager_run(
            plan.project_id,
            job=JOB,
            trigger=trigger,
            subject=subject_of(plan),
            initiator=manager.OPERATOR if trigger == REQUESTED else manager.AUTONOMOUS,
        ) as current:
            current.uses(runner_id=plan.runner_id, cli=plan.cli, model=plan.model)
            await _run_recorded(plan, trigger)
    except Exception:  # noqa: BLE001 -- a background task must not raise
        logger.warning("pre-mortem run failed for %s", plan.document_id, exc_info=True)
    finally:
        _running.discard((plan.project_id, plan.document_id, plan.pass_))


async def _run_recorded(plan: Plan, trigger: str) -> None:
    try:
        await run(plan, trigger=trigger)
    except Exception as exc:  # noqa: BLE001 -- a background task must not raise
        logger.warning("pre-mortem failed for %s", plan.document_id, exc_info=True)
        try:
            async with async_session_factory() as db:
                await manager.record_firing(
                    db,
                    plan.project_id,
                    job=JOB,
                    trigger=trigger,
                    subject=subject_of(plan),
                    runner_id=plan.runner_id,
                    cli=plan.cli,
                    model=plan.model,
                    outcome="failed",
                    detail=f"The firing failed: {exc}",
                    duration_ms=0,
                    usage=None,
                    extra=_extra(plan, []),
                )
        except Exception:  # noqa: BLE001
            logger.warning("could not record a failed pre-mortem", exc_info=True)


async def request(db: AsyncSession, project_id: str, path: str, pass_: str = REQUIREMENTS) -> None:
    """Run the pre-mortem's *pass_* on the document now, or `CannotRunError`. A build pass of a
    document none of whose tasks declares files is refused (409 `no_task_files`, FR-6). The claim
    is taken with no await after the check, so a second press cannot get past it."""
    document = await find_document(db, project_id, path)
    if document is None:
        raise CannotRunError(f"No document '{path}'", status=404)
    job, runner = await gate(db, project_id, REQUESTED)
    if not await _identifiers(db, project_id, document.id):
        raise CannotRunError(
            "This document has no requirements yet, so there is nothing to run a pre-mortem on."
        )
    if pass_ == BUILD:
        workspace = await project_workspace.resolve_project_workspace(db, project_id)
        if not declares_files(spec_documents.read_payload(workspace, document.path)):
            raise CannotRunError(
                "None of this document's tasks declares files, so a build pass has nothing to "
                "look at: write the tasks with the files each one edits first.",
                code="no_task_files",
            )
    plan = _plan(document, job, runner, pass_)
    claim = (project_id, document.id, pass_)
    if claim in _running:
        raise CannotRunError(f"A pre-mortem {pass_} pass of this document is in progress.")
    _running.add(claim)
    _spawn(_run_claimed(plan, REQUESTED))


async def _fire_passes(project_id: str, document_id: str, passes: List[str]) -> None:
    """The passes one commit staged, one after the other, so a build pass staged with the
    requirements pass reads after it is written."""
    for pass_ in passes:
        await _fire_automatic(project_id, document_id, pass_)


async def _fire_automatic(project_id: str, document_id: str, pass_: str = REQUIREMENTS) -> None:
    """The automatic entry: a document not reviewed now is simply not reviewed, and nothing here
    raises into the event loop. The claim is taken before anything awaits, and only then is a
    completed firing looked for: checked the other way round, a firing that completed between the
    look and the claim left both free, and a second leave fired twice."""
    subject = {"document": document_id}
    claim = (project_id, document_id, pass_)
    if claim in _running:
        return
    _running.add(claim)
    try:
        await _fire_claimed(project_id, document_id, subject, pass_)
    finally:
        _running.discard(claim)


def _ready(pass_: str, payload: Optional[Dict[str, Any]]) -> bool:
    """Whether the document holds what *pass_* reads: criteria, or a task declaring files."""
    if pass_ == BUILD:
        return declares_files(payload)
    return bool((payload or {}).get("acceptance_criteria"))


async def _fire_claimed(
    project_id: str, document_id: str, subject: Dict[str, Any], pass_: str = REQUIREMENTS
) -> None:
    trigger = AUTOMATIC_TRIGGER[pass_]
    try:
        async with async_session_factory() as db:
            job, runner = await gate(db, project_id, trigger)
            document = await db.get(SpecDocument, document_id)
            if document is None:
                return
            # Automatic only until one of this pass has completed; after that a re-run is the
            # button's (FR-6). Each pass has its own three attempts (FR-1).
            if await has_completed(db, project_id, document_id, pass_):
                return
            if await automatic_firings(db, project_id, document_id, pass_) >= AUTOMATIC_CAP:
                return
            workspace = await project_workspace.resolve_project_workspace(db, project_id)
            payload = spec_documents.read_payload(workspace, document.path)
            if not _ready(pass_, payload):
                return
            plan = _plan(document, job, runner, pass_)
    except CannotRunError as refusal:
        if refusal.no_runner:
            async with manager.manager_run(
                project_id,
                job=JOB,
                trigger=trigger,
                subject=subject,
                initiator=manager.AUTONOMOUS,
            ):
                await manager.record_no_runner(
                    project_id,
                    job=JOB,
                    trigger=trigger,
                    subject=subject,
                    extra={"findings": [], "pass": pass_},
                )
        return
    except Exception:  # noqa: BLE001 -- a background task must not raise
        logger.warning("pre-mortem could not start for %s", document_id, exc_info=True)
        return
    await _run_claimed(plan, trigger)


_PENDING_KEY = "pre_mortem_pending"


def fire_after_commit(
    session: AsyncSession, document: SpecDocument, pass_: str = REQUIREMENTS
) -> None:
    """Fire *pass_* for *document* once the session's root transaction commits, and never if it
    does not. Whether the job is on and automatic is judged when it fires."""
    pending = session.sync_session.info.setdefault(_PENDING_KEY, set())
    pending.add((document.project_id, document.id, pass_))


@event.listens_for(Session, "after_commit")
def _fire_pending(session: Session) -> None:
    if session.in_nested_transaction():
        return
    pending = session.info.pop(_PENDING_KEY, set())
    if not pending:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("no event loop to fire the pre-mortem; it will not fire for this move")
        return
    staged: Dict[Tuple[str, str], Set[str]] = {}
    for project_id, document_id, pass_ in pending:
        staged.setdefault((project_id, document_id), set()).add(pass_)
    for (project_id, document_id), passes in staged.items():
        _spawn(_fire_passes(project_id, document_id, [p for p in PASSES if p in passes]))


@event.listens_for(Session, "after_transaction_end")
def _drop_pending(session: Session, transaction) -> None:
    if transaction.parent is None:
        session.info.pop(_PENDING_KEY, None)


async def settled() -> None:
    """Wait for the firings under way (tests, and a clean shutdown)."""
    while _in_flight:
        await asyncio.gather(*list(_in_flight), return_exceptions=True)


async def _events(db: AsyncSession, project_id: str, document_id: str) -> List[EventLog]:
    return list(
        (
            await db.execute(
                select(EventLog)
                .where(
                    EventLog.project_id == project_id,
                    is_event(manager.FIRED_EVENT),
                    fired_job == JOB,
                    fired_document == document_id,
                )
                .order_by(EventLog.timestamp.desc(), EventLog.id.desc())
            )
        )
        .scalars()
        .all()
    )


def _newest_written(rows: List[EventLog], pass_: str) -> Optional[EventLog]:
    """The newest firing of *pass_* that wrote findings, of *rows* newest first: the one of that
    pass to answer (FR-5)."""
    return next(
        (
            row
            for row in rows
            if pass_of(row.data) == pass_
            and (row.data or {}).get("outcome") == "written"
            and (row.data or {}).get("findings")
        ),
        None,
    )


async def has_completed(
    db: AsyncSession, project_id: str, document_id: str, pass_: str = REQUIREMENTS
) -> bool:
    """Whether the document has a firing of *pass_* that wrote findings or found none; a failed
    one does not count, so the automatic firing tries again (FR-6)."""
    return any(
        (row.data or {}).get("outcome") in COMPLETED and pass_of(row.data) == pass_
        for row in await _events(db, project_id, document_id)
    )


async def automatic_firings(
    db: AsyncSession, project_id: str, document_id: str, pass_: str = REQUIREMENTS
) -> int:
    """How many automatic firings of *pass_* the document has had, whatever their outcome (D4,
    counted per pass by FR-1)."""
    return sum(
        1
        for row in await _events(db, project_id, document_id)
        if (row.data or {}).get("trigger") == AUTOMATIC_TRIGGER[pass_]
        and pass_of(row.data) == pass_
    )


async def answers_by_firing(
    db: AsyncSession, project_id: str, document_id: str
) -> Dict[str, Dict[int, Dict[str, Any]]]:
    """Each firing's answers, by firing id then finding number (1-based), as `{note, by, at}`. A
    later answer to the same finding replaces an earlier one."""
    rows = (
        (
            await db.execute(
                select(EventLog)
                .where(
                    EventLog.project_id == project_id,
                    is_event(ANSWER_EVENT),
                    answer_document == document_id,
                )
                .order_by(EventLog.timestamp, EventLog.id)
            )
        )
        .scalars()
        .all()
    )
    answers: Dict[str, Dict[int, Dict[str, Any]]] = {}
    for row in rows:
        data = row.data or {}
        firing = data.get("firing")
        if not firing:
            continue
        given = {
            "note": data.get("note") or "",
            "by": row.agent or data.get("by") or "",
            "at": row.timestamp.isoformat(),
        }
        for number in data.get("findings") or []:
            if isinstance(number, int):
                answers.setdefault(firing, {})[number] = given
    return answers


async def list_for_document(
    db: AsyncSession, project_id: str, document_id: str
) -> List[Dict[str, Any]]:
    """The document's pre-mortems, written or not, newest first (the contract's `PreMortem`). Each
    finding carries its `answer` (the contract's `PreMortemAnswer`), or null while unanswered."""
    answers = await answers_by_firing(db, project_id, document_id)
    listed = []
    for row in await _events(db, project_id, document_id):
        data = row.data or {}
        given = answers.get(row.id, {})
        listed.append(
            {
                "id": row.id,
                "at": row.timestamp.isoformat(),
                "trigger": data.get("trigger"),
                "pass": pass_of(data),
                "prompt_version": data.get("prompt_version"),
                "model": data.get("model"),
                "outcome": data.get("outcome"),
                "detail": data.get("detail"),
                "cost_usd_micros": (data.get("usage") or {}).get("cost_usd_micros"),
                # The firing's call in its own unit, with the estimate `manager.record_firing`
                # fixed as it was recorded (spend-units D4).
                "spend": manager.firing_spend([data]),
                "findings": [
                    {**finding, "answer": given.get(number)}
                    for number, finding in enumerate(data.get("findings") or [], start=1)
                ],
            }
        )
    return listed


@dataclass(frozen=True)
class OpenFindings:
    """The newest written firing of one pass of a document and which of its findings are
    unanswered."""

    firing: EventLog
    findings: List[Dict[str, Any]]
    unanswered: List[int]
    pass_: str = REQUIREMENTS


async def open_findings(db: AsyncSession, project_id: str, document_id: str) -> List[OpenFindings]:
    """The newest written firing of each pass with its unanswered finding numbers, requirements
    pass first; a pass with no written firing is left out, so a document with none answers []
    (FR-5: a build-pass firing never hides the requirements pass's findings)."""
    rows = await _events(db, project_id, document_id)
    current = [(pass_, _newest_written(rows, pass_)) for pass_ in PASSES]
    if not any(latest is not None for _, latest in current):
        return []
    answers = await answers_by_firing(db, project_id, document_id)
    found = []
    for pass_, latest in current:
        if latest is None:
            continue
        findings = list(latest.data["findings"])
        given = answers.get(latest.id, {})
        left = [number for number in range(1, len(findings) + 1) if number not in given]
        found.append(OpenFindings(latest, findings, left, pass_))
    return found


async def unanswered(db: AsyncSession, document: SpecDocument) -> Optional[Tuple[int, int]]:
    """`(unanswered, total)` over each pass's newest written pre-mortem, or None with none
    written: what the check's `pre_mortem_unanswered` gap reports (FR-5)."""
    found = await open_findings(db, document.project_id, document.id)
    if not found:
        return None
    return sum(len(f.unanswered) for f in found), sum(len(f.findings) for f in found)


async def answer(
    db: AsyncSession,
    document: SpecDocument,
    *,
    agent: str,
    firing: str,
    note: str,
    finding: Optional[int] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Record the author's answer to finding *finding* of *firing*, or to every unanswered finding
    of it when *finding* is None (FR-4). Refused with `AnswerRefusedError`, writing nothing: an
    empty note (422 `note_required`), an agent that is not one of the document's authors (403
    `not_author`), a document with no written pre-mortem (404 `no_written_pre_mortem`), a firing
    that is not the newest written one, unknown ids included (409 `firing_not_newest`, naming the
    newest), a finding number the firing does not have (422 `finding_unknown`), and an answer to
    all when none is left (409 `nothing_unanswered`). The caller commits."""
    from . import spec_amendments
    from .utils import persist_event

    text = (note or "").strip()
    if not text:
        raise AnswerRefusedError(
            "an answer needs a note saying what you did about the finding (what you changed in "
            "the document, or why it needs no change); nothing was recorded",
            code="note_required",
        )
    if len(text) > NOTE_CHARS:
        raise AnswerRefusedError(
            f"the note is longer than {NOTE_CHARS} characters", code="note_too_long"
        )
    writers = await spec_amendments.authors(db, document)
    if agent not in writers:
        named = ", ".join(writers) or "nobody yet"
        raise AnswerRefusedError(
            "only the document's author answers its pre-mortem (a profile that saved its "
            f"content before its first approval: {named}); tell the author what you found "
            "instead",
            code="not_author",
            status=403,
        )
    current = await open_findings(db, document.project_id, document.id)
    if not current:
        raise AnswerRefusedError(
            "this document has no written pre-mortem, so there is nothing to answer",
            code="no_written_pre_mortem",
            status=404,
        )
    found = next((each for each in current if each.firing.id == firing), None)
    if found is None:
        newest = await _newest_for(db, document, firing, current)
        named = " and ".join(
            f"'{each.firing.id}' ({PASS_TITLES[each.pass_].lower()})" for each in current
        )
        raise AnswerRefusedError(
            f"'{firing}' is not the newest written pre-mortem of its pass: answer "
            f"'{newest.firing.id}', whose findings are the ones still to answer (this document's "
            f"newest written firings are {named})",
            code="firing_not_newest",
            status=409,
            newest=newest.firing.id,
        )
    if finding is not None:
        if finding < 1 or finding > len(found.findings):
            raise AnswerRefusedError(
                f"the pre-mortem '{firing}' has findings 1 to {len(found.findings)}, not {finding}",
                code="finding_unknown",
            )
        numbers = [finding]
    else:
        numbers = list(found.unanswered)
        if not numbers:
            raise AnswerRefusedError(
                f"every finding of the pre-mortem '{firing}' is already answered",
                code="nothing_unanswered",
                status=409,
            )
    await persist_event(
        db,
        document.project_id,
        ANSWER_EVENT,
        {
            "document": document.id,
            "path": document.path,
            "firing": firing,
            "findings": numbers,
            "note": text,
            "by": agent,
            "run_id": run_id,
        },
        agent=agent,
        commit=False,
    )
    return {
        "path": document.path,
        "firing": firing,
        "answered": numbers,
        "unanswered": [number for number in found.unanswered if number not in numbers],
        "total": len(found.findings),
    }


async def _newest_for(
    db: AsyncSession, document: SpecDocument, firing: str, current: List[OpenFindings]
) -> OpenFindings:
    """The current firing an answer to *firing* should have named: the newest written one of
    *firing*'s own pass, or for an id that is no firing of this document, the first with findings
    still to answer."""
    row = next(
        (row for row in await _events(db, document.project_id, document.id) if row.id == firing),
        None,
    )
    if row is not None:
        same = next((each for each in current if each.pass_ == pass_of(row.data)), None)
        if same is not None:
            return same
    return next((each for each in current if each.unanswered), current[0])


def _finding_line(number: int, finding: Dict[str, Any]) -> str:
    tag = f"{finding['requirement']}: " if finding.get("requirement") else ""
    if finding.get("kind"):
        tag = f"[kind {finding['kind']}] {tag}"
    cites = f" (cites: {', '.join(finding['cites'])})" if finding.get("cites") else ""
    return f"  {number}. {tag}{finding.get('story', '')}{cites}"


async def briefing_lines(
    db: AsyncSession, project_id: str, document_id: str, agent: Optional[str] = None
) -> List[str]:
    """The `### Pre-mortem findings` block of the author's turn with the document open: each
    pass's newest written firing's unanswered findings and how to answer them (FR-3, and FR-5 of
    the passes). Empty when the document has no written firing, when every finding is answered,
    and for an *agent* that is not its author."""
    current = [
        found for found in await open_findings(db, project_id, document_id) if found.unanswered
    ]
    if not current:
        return []
    document = await db.get(SpecDocument, document_id)
    if document is None:
        return []
    if agent is not None:
        from . import spec_amendments

        if agent not in await spec_amendments.authors(db, document):
            return []
    lines = [HEADING]
    for found in current:
        latest = found.firing
        lines.append(
            f"- The {PASS_TITLES[found.pass_].lower()} of this document's pre-mortem "
            f"(`{latest.id}`, {latest.timestamp.date().isoformat()}) assumed the change shipped "
            f"and failed. {len(found.unanswered)} of its {len(found.findings)} findings are "
            "unanswered:"
        )
        for number in found.unanswered:
            lines.append(_finding_line(number, found.findings[number - 1]))
    lines.append(
        "- **Fix what you can in the document yourself** -- a missing case, a criterion that would "
        "pass for the wrong reason, a conflict the design does not name -- and say what you "
        "changed. **Bring the rest to the operator as questions**, under the questioning rule, "
        "where only they can decide."
    )
    lines.append(
        "- **Answer each finding once you have dealt with it**, with a note of what you did: "
        + " or ".join(
            f'`answer_pre_mortem(path="{document.path}", firing="{found.firing.id}", note=...)`'
            for found in current
        )
        + " with `finding=<number>` for one, or without `finding` for every unanswered one of "
        "that firing at once; each pass is answered on its own firing. Until each is answered, "
        "the document's check reports a `pre_mortem_unanswered` gap and it is not ready to "
        "approve."
    )
    lines.append("")
    return lines


# The reviewer names the finding a send-back matches (`the-pre-mortem-is-grounded-in-this-project-
# s-past-failures`, FR-7 to FR-9): briefed each pass's newest written firing, the reviewer's answer
# is one appended `pre_mortem_finding_named` event written with the send-back -- no column, no
# migration -- and a send-back with no such row reads as not answered, distinct from none.
NAMED_EVENT = "pre_mortem_finding_named"
NAMED = "named"
NONE = "none"
REVIEW_HEADING = "## Pre-mortem findings to judge"


async def _current_written(db: AsyncSession, project_id: str, document_id: str) -> List[EventLog]:
    """The newest written firing of each pass, requirements pass first."""
    rows = await _events(db, project_id, document_id)
    return [latest for pass_ in PASSES if (latest := _newest_written(rows, pass_)) is not None]


async def review_lines(db: AsyncSession, task: Any) -> List[str]:
    """The review briefing's findings section (FR-7): every finding of each pass's newest written
    firing of *task*'s document, with the firing id, number, pass and story, and how to name the one
    a send-back matches. Empty for a task of no document, or of one with no written findings."""
    if not getattr(task, "spec_document_id", None):
        return []
    current = await _current_written(db, task.project_id, task.spec_document_id)
    if not current:
        return []
    lines = [
        REVIEW_HEADING,
        "",
        "Before this work was built, the pre-mortem assumed the change shipped and failed, and "
        "said how. You decide whether one of those stories came true:",
    ]
    for firing in current:
        title = PASS_TITLES[pass_of(firing.data)].lower()
        lines.append(f"- The {title}, firing `{firing.id}`:")
        for number, finding in enumerate(firing.data["findings"], start=1):
            lines.append(_finding_line(number, finding))
    lines.append(
        "- **When you send this task back, name the finding your send-back matches**: "
        'update_task(..., status="revision_needed", pre_mortem_finding={"firing": "<firing id>", '
        '"finding": <number>}), or pre_mortem_finding="none" when it matches none of them. '
        "Approving names nothing."
    )
    lines.append("")
    return lines


async def resolve_named(db: AsyncSession, task: Any, value: Any) -> Dict[str, Any]:
    """The reviewer's *value* for `pre_mortem_finding` on a send-back of *task*, checked before any
    write (FR-8): `"none"`, or `{"firing", "finding"}` naming a finding of a written pre-mortem of
    the task's document. Refused with `AnswerRefusedError` (422) `pre_mortem_firing_unknown` or
    `pre_mortem_finding_unknown`; returns the event's data less the transition."""
    document = getattr(task, "spec_document_id", None)
    base = {"task_id": task.id, "document": document}
    if value == NONE:
        return {**base, "firing": None, "finding": None, "answer": NONE}
    firing_id = value.get("firing") if isinstance(value, dict) else None
    number = value.get("finding") if isinstance(value, dict) else None
    if not isinstance(firing_id, str) or not firing_id.strip():
        raise AnswerRefusedError(
            'pre_mortem_finding is {"firing": "<firing id>", "finding": <number>} or "none"; '
            "nothing was changed",
            code="pre_mortem_firing_unknown",
        )
    current = await _current_written(db, task.project_id, document) if document else []
    rows = await _events(db, task.project_id, document) if document else []
    firing = next(
        (
            row
            for row in rows
            if row.id == firing_id
            and (row.data or {}).get("outcome") == "written"
            and (row.data or {}).get("findings")
        ),
        None,
    )
    if firing is None:
        named = " and ".join(f"'{row.id}'" for row in current)
        raise AnswerRefusedError(
            f"'{firing_id}' is not a written pre-mortem of {task.id}'s spec document"
            + (f" (its newest written firings are {named})" if named else " (it has none)")
            + '; name one of its findings, or "none". Nothing was changed.',
            code="pre_mortem_firing_unknown",
        )
    total = len(firing.data["findings"])
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= total:
        raise AnswerRefusedError(
            f"the pre-mortem '{firing_id}' has findings 1 to {total}, not {number!r}. Nothing was "
            "changed.",
            code="pre_mortem_finding_unknown",
        )
    return {**base, "firing": firing_id, "finding": number, "answer": NAMED}


async def record_named(
    db: AsyncSession,
    project_id: str,
    resolved: Dict[str, Any],
    *,
    transition_id: str,
    agent: Optional[str],
) -> None:
    """Stage the `pre_mortem_finding_named` row of one send-back, in the caller's transaction."""
    from .utils import persist_event

    await persist_event(
        db,
        project_id,
        NAMED_EVENT,
        {**resolved, "transition_id": transition_id},
        agent=agent,
        commit=False,
    )
