"""The checks that decide whether a document may be approved, reported on every save and Check.

Every one of these was a bullet in `aw-spec-propose.md`'s step 7b, where the
model was asked to run them on itself and report the result:

    "Every requirement is referenced by at least one acceptance criterion **and**
    one task; every task references at least one requirement. Report both
    directions — an orphan in either direction is a real gap, not a formatting
    nit."

That is an algorithm, and asking its subject to run it is the `unverifiable_claim`
failure mode by construction — a model that reports success without checking is
indistinguishable, in a status column, from one that checked.

They are separate from `spec_payload.validate_payload` on purpose. That answers
"is this well formed?" and runs on every save, because a document being written
is incomplete and refusing to store it would make exploring impossible. This
answers "is this finished?" and runs at the transition, where being incomplete
is the whole point of asking.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from typing import AbstractSet, Dict, List, Mapping, Optional, Tuple

from .spec_digest import digest_of_criterion
from .spec_payload import SpecPayload, fold_path

# The marker the skills used for an unresolved question, kept because documents
# and habits already use it. Matched case-insensitively and tolerant of spacing.
CLARIFICATION_RE = re.compile(r"\[\s*needs[ _-]?clarification", re.IGNORECASE)

#: The modals whose requirement must be demonstrated by a criterion. A SHOULD or MAY with none is
#: not a gap (approve-lists-what-is-missing-and-can-approve-anyway, FR-2).
CRITERION_MODALS = ("MUST", "SHALL")

#: The findings approving anyway cannot pass. Most make approval's own work wrong: the board
#: cannot be materialised, the writer is broken, or the roadmap link is false (FR-3, D2).
#: `criteria_unconfirmed` is the exception, a policy refusal by the operator's decision of
#: 2026-11-18 (`existing-behaviour-is-caught-before-the-build` D5): a warning approved past at
#: night produces the very stall at the drive baseline that it exists to prevent.
#: Every other finding describes completeness, and is a gap the operator may approve over.
REFUSAL_CODES = frozenset(
    {
        "depends_on_unresolved",
        "dependency_cycle",
        "unknown_field",
        "roadmap_not_approved",
        "roadmap_slice_unknown",
        "roadmap_without_slices",
        "criteria_unconfirmed",
    }
)

#: The agent tool that records a criterion's confirmation, named in the gap so it can be acted on.
CONFIRM_TOOL = "confirm_acceptance_criteria"


@dataclass(frozen=True)
class Finding:
    """One reason the document is not ready, and where to look.

    `where` is not decoration. A refusal the author cannot act on produces a
    retry loop, which is what a prose contract full of "should" produced.
    """

    code: str
    where: str
    message: str

    def to_dict(self) -> dict:
        return {"code": self.code, "where": self.where, "message": self.message}


@dataclass(frozen=True)
class RoadmapState:
    """What a slice document's link needs to know about the roadmap it names (C1a D3).

    Resolved by the caller from the database and the roadmap's file, as `approved_document_paths`
    is, so this module stays a pure function of its inputs.
    """

    phase: str
    title: str
    slice_keys: Tuple[str, ...]
    # The roadmap's unresolved questions that wait for a slice, by slice key (F573).
    slice_questions: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)


def _text_fields(payload: SpecPayload) -> List[tuple]:
    fields = [
        ("summary", payload.summary),
        ("problem", payload.problem),
        ("design", payload.design),
        ("lifecycle", payload.lifecycle),
    ]
    for index, requirement in enumerate(payload.requirements):
        fields.append((f"requirements[{index}].statement", requirement.statement))
    return fields


def _first_cycle(local_edges: Dict[str, List[str]]) -> Optional[List[str]]:
    """The first cycle found among locally-declared tasks, as the sequence of keys walked.

    `local_edges` already excludes imported entries — they resolve to a task in another,
    already-approved document, so they are leaves by construction and cannot participate in a
    cycle within this one. Depth-first with a recursion-stack (grey/black) set: the graph is a
    handful of tasks per document, not a scale that needs anything cleverer.
    """
    unvisited, visiting, done = 0, 1, 2
    color = dict.fromkeys(local_edges, unvisited)
    stack: List[str] = []

    def visit(key: str) -> Optional[List[str]]:
        color[key] = visiting
        stack.append(key)
        for neighbour in local_edges.get(key, []):
            if neighbour not in local_edges:
                continue  # not a locally-declared task; cannot close a cycle
            if color[neighbour] == visiting:
                return stack[stack.index(neighbour) :] + [neighbour]
            if color[neighbour] == unvisited:
                found = visit(neighbour)
                if found:
                    return found
        stack.pop()
        color[key] = done
        return None

    for key in local_edges:
        if color[key] == unvisited:
            found = visit(key)
            if found:
                return found
    return None


def is_capability_draft(payload: SpecPayload, proposed: AbstractSet[str]) -> bool:
    """A change that only drafts capabilities a system map proposes: no tasks, nothing in
    `capabilities.changes`, and every title in `capabilities.creates` among `proposed` (casefolded
    titles). Narrowed so an ordinary change that forgot its tasks still draws
    `requirement_without_task` (`a-project-with-no-specs-is-offered-a-start` FR-11)."""
    link = payload.capabilities
    if payload.kind != "change-spec" or payload.tasks or link is None:
        return False
    if link.changes or not link.creates:
        return False
    return all(created.title.strip().casefold() in proposed for created in link.creates)


def check(
    payload: SpecPayload,
    *,
    board_served: Optional[AbstractSet[str]] = None,
    approved_document_paths: Optional[AbstractSet[str]] = None,
    roadmaps: Optional[Mapping[str, RoadmapState]] = None,
    proposed_capabilities: Optional[AbstractSet[str]] = None,
    confirmations: Optional[Mapping[str, str]] = None,
) -> List[Finding]:
    """Everything wrong with this document, not just the first thing.

    Reporting one problem per attempt turns a five-problem document into five
    round trips.

    `board_served` is the set of requirement keys a real task-board task already links to,
    independent of what the document's own `tasks[]` declares. Without it, an operator or agent who
    hand-creates board tasks before proposing gets `requirement_without_task` anyway, and then
    `materialise()` mints a second, overlapping set of tasks on approval — two decompositions with
    nothing reconciling them. The document's own `tasks[]` and the real board converge here instead.
    The caller also counts a requirement accepted evidence already demonstrates (F752,
    `spec_service.served_keys`): work built before its change was written has no task to name.

    `approved_document_paths` is the set of this project's currently-approved document paths,
    supplied the same way `board_served` is — this module stays a pure function of its inputs,
    never touching the database itself. Used to check an import (`Task.from_`) names a document
    that has actually materialised the task it claims to reference.

    `roadmaps` maps a roadmap path to its state, for the roadmap a slice document names. A path
    absent from it is a roadmap that does not exist.

    `proposed_capabilities` is every capability title a system map of the project proposes,
    casefolded (`spec_capability_links.proposed_titles`), for `is_capability_draft`.

    `confirmations` maps a criterion key to the digest its confirmation was taken against
    (`spec_criterion_confirmations.digests`). A key absent from it has no confirmation.
    """
    findings: List[Finding] = []
    # A capability states what the system does; the changes folded into it carry the tasks and the
    # non-goals, so neither is asked of it (F534).
    capability = payload.kind == "capability"
    # A capability draft describes behaviour that already exists, so "nothing implements it" is
    # wrong for each of its requirements (`a-project-with-no-specs-is-offered-a-start` FR-11).
    draft = is_capability_draft(payload, proposed_capabilities or frozenset())
    served = board_served or frozenset()
    approved = approved_document_paths or frozenset()

    all_task_keys = {task.key for task in payload.tasks}
    for index, task in enumerate(payload.tasks):
        for position, dep in enumerate(task.depends_on):
            if dep not in all_task_keys:
                findings.append(
                    Finding(
                        "depends_on_unresolved",
                        f"tasks[{index}].depends_on[{position}]",
                        f"{dep!r} names neither a task declared in this document nor an "
                        "imported entry's key, so nothing satisfies it",
                    )
                )
        if task.from_ is not None and task.from_.document not in approved:
            findings.append(
                Finding(
                    "import_not_approved",
                    f"tasks[{index}]",
                    f"{task.key!r} imports {task.from_.key!r} from "
                    f"{task.from_.document!r}, which is not approved — an import can only name "
                    "a document whose task has already materialised",
                )
            )

    local_edges = {task.key: list(task.depends_on) for task in payload.tasks if task.from_ is None}
    cycle = _first_cycle(local_edges)
    if cycle:
        findings.append(
            Finding(
                "dependency_cycle",
                "tasks",
                "a cycle among locally-declared tasks: "
                + " -> ".join(cycle)
                + " — cycles are detected within this document only, not across documents",
            )
        )

    if payload.kind == "roadmap":
        # A roadmap asserts its slices, not requirements: those are written in each slice's change
        # document when that slice is next (C1a D3).
        if not payload.slices:
            findings.append(
                Finding(
                    "roadmap_without_slices",
                    "slices",
                    "a roadmap with no slices plans nothing; list the slices in the order they "
                    "are built",
                )
            )
    elif not payload.requirements:
        findings.append(
            Finding(
                "no_requirements",
                "requirements",
                "a document with no requirements asserts nothing that can be satisfied or violated",
            )
        )

    if not payload.scope.non_goals and not capability:
        findings.append(
            Finding(
                "non_goals_empty",
                "scope.non_goals",
                "state what is out of scope; omission is silence, not a non-goal",
            )
        )

    covered = {criterion.requirement for criterion in payload.acceptance_criteria}
    tasked = {key for task in payload.tasks for key in task.requirements}

    for index, requirement in enumerate(payload.requirements):
        where = f"requirements[{index}]"
        if requirement.modal in CRITERION_MODALS and requirement.key not in covered:
            findings.append(
                Finding(
                    "requirement_without_criterion",
                    where,
                    f"{requirement.key!r} has no acceptance criterion, so nothing demonstrates it",
                )
            )
        if (
            not capability
            and not draft
            and requirement.key not in tasked
            and requirement.key not in served
        ):
            findings.append(
                Finding(
                    "requirement_without_task",
                    where,
                    f"{requirement.key!r} is in neither the document's own tasks[] nor a task "
                    "already on the board, and no accepted evidence demonstrates it, so nothing "
                    "implements it (for work already built, record its evidence)",
                )
            )

    # The other direction, reported separately. An orphan either way is a real
    # gap, and only reporting one of them lets the other class hide.
    for index, task in enumerate(payload.tasks):
        if not task.requirements:
            findings.append(
                Finding(
                    "task_without_requirement",
                    f"tasks[{index}]",
                    f"{task.key!r} traces to no requirement, so it is work nobody asked for",
                )
            )

    slice_keys = {item.key for item in payload.slices or []}
    for index, question in enumerate(payload.open_questions):
        if question.slice is not None and (
            payload.kind != "roadmap" or question.slice not in slice_keys
        ):
            findings.append(
                Finding(
                    "question_slice_unknown",
                    f"open_questions[{index}].slice",
                    f"names slice {question.slice!r}, which "
                    + (
                        "only a roadmap's question can name"
                        if payload.kind != "roadmap"
                        else f"this roadmap does not hold (its slices: {', '.join(sorted(slice_keys)) or 'none'})"
                    ),
                )
            )
        elif question.slice is not None:
            # It waits for its slice's change document (F573): the roadmap's answer is "later".
            continue
        if not question.resolved:
            findings.append(
                Finding(
                    "unresolved_question",
                    f"open_questions[{index}]",
                    "resolve it or drop it; a guess written as a requirement is built on as a decision",
                )
            )

    for where, text in _text_fields(payload):
        if text and CLARIFICATION_RE.search(text):
            findings.append(
                Finding(
                    "clarification_marker",
                    where,
                    "an unresolved clarification marker is still in the text",
                )
            )

    findings.extend(_unknown_field_findings(payload))

    if payload.kind == "roadmap":
        for index, item in enumerate(payload.slices):
            if len(item.done.split()) < _OUTCOME_WORDS:
                findings.append(
                    Finding(
                        "slice_done_empty",
                        f"slices[{index}].done",
                        f"slice {item.key!r} does not say how anyone can tell it is finished; "
                        "state the outcome that shows it is done",
                    )
                )

    if payload.roadmap is not None:
        findings.extend(_roadmap_link_findings(payload, roadmaps or {}))

    # D4: only a change-spec document declares delivery — no other kind is asked.
    if payload.kind == "change-spec":
        if payload.delivery is None:
            findings.append(
                Finding(
                    "delivery_unanswered",
                    "delivery",
                    "ask how this document's tasks will be worked once approved: a flow "
                    "(with a default agent and a stop condition) or no flow at all",
                )
            )
        elif payload.delivery.mode == "flow" and (
            not payload.delivery.agent
            or not (payload.delivery.stop_when_queue_empties or payload.delivery.stop_at)
        ):
            findings.append(
                Finding(
                    "delivery_flow_incomplete",
                    "delivery",
                    "a flow delivery needs a default agent and at least one stop condition "
                    "(stop_when_queue_empties or stop_at)",
                )
            )

    if payload.kind == "change-spec":
        findings.extend(unconfirmed_criteria_findings(payload, confirmations or {}))

    return findings


def unconfirmed_keys(payload: SpecPayload, confirmations: Mapping[str, str]) -> List[str]:
    """The keys of the criteria with no current confirmation, in document order: none recorded,
    or one taken against a different wording or guard flag (D2)."""
    return [
        criterion.key
        for criterion in payload.acceptance_criteria
        if confirmations.get(criterion.key) != digest_of_criterion(criterion)
    ]


def unconfirmed_criteria_findings(
    payload: SpecPayload, confirmations: Mapping[str, str]
) -> List[Finding]:
    """`criteria_unconfirmed` while any criterion lacks a current confirmation
    (`existing-behaviour-is-caught-before-the-build` FR-2, FR-4, FR-8). None for a document with no
    criteria."""
    keys = unconfirmed_keys(payload, confirmations)
    if not keys:
        return []
    return [
        Finding(
            "criteria_unconfirmed",
            "acceptance_criteria",
            "no current confirmation for "
            + ", ".join(repr(key) for key in keys)
            + ": check each against the current code; one that already holds is marked "
            "guard: true or rewritten so it fails until the change is built. Then record with "
            f"{CONFIRM_TOOL} that it is new behaviour or a guard. A criterion reworded or with "
            "its guard flag changed since its confirmation is confirmed again",
        )
    ]


def split(findings: List[Finding]) -> Tuple[List[Finding], List[Finding]]:
    """`findings` as (refusals, gaps), each in the order given."""
    refusals = [f for f in findings if f.code in REFUSAL_CODES]
    return refusals, [f for f in findings if f.code not in REFUSAL_CODES]


def approval_gaps(payload: SpecPayload) -> List[Finding]:
    """The gaps approval lists beyond `check`: a criterion nobody is named to check, and a change
    whose first task is not its acceptance drive (FR-2).

    Kept out of `check` so a Check does not list them; a save's `warnings` carry them too (F1124),
    since an author told "ready" and then stopped at Approve costs the operator a round trip.
    """
    gaps: List[Finding] = []
    for index, criterion in enumerate(payload.acceptance_criteria):
        absent = [name for name in ("how_to_check", "checked_by") if not getattr(criterion, name)]
        if absent:
            gaps.append(
                Finding(
                    "criterion_without_check",
                    f"acceptance_criteria[{index}]",
                    f"{criterion.key!r} has no {' and no '.join(absent)}, so nobody is named to "
                    "check it or how",
                )
            )
    if payload.kind == "change-spec":
        gaps.extend(_acceptance_drive_findings(payload))
        gaps.extend(drive_criterion_findings(payload))
    gaps.extend(stage_sampling_findings(payload))
    return gaps


def _stated(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def drive_criterion_findings(payload: SpecPayload) -> List[Finding]:
    """The acceptance drive's criterion: marked, and saying where it runs and what happens when it
    cannot (`specs-catch-missing-refresh-paths-...` FR-1). Warnings, never refusals (FR-8).

    The drive's check is marked `drive: true` rather than guessed, because the drive task's
    requirements also carry unit-test criteria. A document with no acceptance-drive task draws
    neither warning; it already draws `no_acceptance_drive`.
    """
    shape = [(t.key, t.from_ is not None, list(t.depends_on)) for t in payload.tasks]
    drive_key = acceptance_drive_key(shape)
    if drive_key is None:
        return []
    drive_task = next(t for t in payload.tasks if t.key == drive_key)
    served = set(drive_task.requirements)
    findings: List[Finding] = []
    if not any(c.drive is True and c.requirement in served for c in payload.acceptance_criteria):
        findings.append(
            Finding(
                "drive_criterion_unmarked",
                f"tasks[{payload.tasks.index(drive_task)}]",
                f"acceptance drive {drive_key!r}: none of the criteria of the requirements it "
                "serves is marked drive: true, so its acceptance drive states neither where it "
                "runs (runs_on) nor what happens when it cannot (if_cannot_run); mark the drive's "
                "criterion and fill both",
            )
        )
    for index, criterion in enumerate(payload.acceptance_criteria):
        if criterion.drive is not True:
            continue
        for name, what in (
            ("runs_on", "where the acceptance drive runs"),
            ("if_cannot_run", "what the run does when it cannot run there"),
        ):
            if not _stated(getattr(criterion, name)):
                findings.append(
                    Finding(
                        "drive_criterion_incomplete",
                        f"acceptance_criteria[{index}].{name}",
                        f"drive criterion {criterion.key!r} has no {name}: state {what}",
                    )
                )
    return findings


def _usable_seconds(value: object) -> bool:
    """A duration is usable only as a number above zero; a bool is not a number here (FR-2)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def stage_sampling_findings(payload: SpecPayload) -> List[Finding]:
    """A criterion's `stages` the drive cannot be sure to observe (FR-2): a stage with no usable
    minimum duration, one shorter than twice the sampling interval (it can fall between two
    samples), and once, no usable sampling interval. Warnings, never refusals (FR-8)."""
    findings: List[Finding] = []
    for index, criterion in enumerate(payload.acceptance_criteria):
        if not criterion.stages:
            continue
        interval = criterion.sample_every_seconds
        usable_interval = _usable_seconds(interval)
        if not usable_interval:
            findings.append(
                Finding(
                    "drive_sampling_unstated",
                    f"acceptance_criteria[{index}].sample_every_seconds",
                    f"criterion {criterion.key!r} lists stages but states no usable "
                    "sample_every_seconds (a number above zero), so nobody can tell whether a "
                    "stage is long enough to be seen",
                )
            )
        for number, stage in enumerate(criterion.stages):
            where = f"acceptance_criteria[{index}].stages[{number}]"
            least = stage.min_seconds
            if not _usable_seconds(least):
                findings.append(
                    Finding(
                        "drive_stage_unsampled",
                        where,
                        f"stage {stage.name!r} of criterion {criterion.key!r} has no usable "
                        "min_seconds (a number above zero); state the shortest time it lasts",
                    )
                )
            elif usable_interval and least < 2 * interval:  # type: ignore[operator]
                findings.append(
                    Finding(
                        "drive_stage_unsampled",
                        where,
                        f"stage {stage.name!r} of criterion {criterion.key!r} lasts at least "
                        f"{least} s, less than twice the {interval} s sampling interval, so it "
                        "can fall between two samples; sample more often or say why it lasts "
                        "longer",
                    )
                )
    return findings


def acceptance_drive_key(tasks: List[Tuple[str, bool, List[str]]]) -> Optional[str]:
    """The key of the change's acceptance drive, or None where it has none (D3).

    *tasks* are `(key, imported, depends_on)` in the document's order. The drive is the first local
    task, where there are two or more, it depends on nothing, and every other local task depends on
    it directly or transitively. Shared by approval's `no_acceptance_drive` gap and the approval
    gate on the drive task itself (`drive_baseline`), so the two never disagree on which task it is.
    """
    local = [(key, deps) for key, imported, deps in tasks if not imported]
    if len(local) < 2:
        return None
    first, first_deps = local[0]
    edges = {key: list(deps) for key, _imported, deps in tasks}

    def waits_on_first(key: str) -> bool:
        seen, todo = set(), list(edges.get(key, []))
        while todo:
            dep = todo.pop()
            if dep == first:
                return True
            if dep not in seen:
                seen.add(dep)
                todo.extend(edges.get(dep, []))
        return False

    if not first_deps and all(waits_on_first(key) for key, _deps in local[1:]):
        return first
    return None


def _acceptance_drive_findings(payload: SpecPayload) -> List[Finding]:
    """A change of two or more tasks whose first is not the drive every other task waits on (D3).

    Structural: the first local task depends on nothing, and every other local task depends on it
    directly or transitively. Imported entries are another document's work and are not counted.
    A last task that runs the drive against the built feature (F1148) waits on every other task,
    so it waits on the first through them and is allowed; a build task that skips the drive is not.
    """
    local = [t for t in payload.tasks if t.from_ is None]
    if len(local) < 2:
        return []
    first = local[0]
    shape = [(t.key, t.from_ is not None, list(t.depends_on)) for t in payload.tasks]
    if acceptance_drive_key(shape) is not None:
        return []
    return [
        Finding(
            "no_acceptance_drive",
            "tasks[0]",
            f"the first task {first.key!r} is not an acceptance drive every other task waits on: "
            "it should depend on nothing, and every other task should depend on it, so the drive "
            "is written and failing before the build",
        )
    ]


_CASE_INSENSITIVE_FS = os.path.normcase("A") == "a" or sys.platform == "darwin"


def _normalise_path(path: str) -> str:
    folded = fold_path(path)
    return folded.lower() if _CASE_INSENSITIVE_FS else folded


def paths_overlap(a: str, b: str) -> Optional[str]:
    """The overlapping path of two declared paths, or None. A directory covers what is beneath it;
    '.' is the repository root and covers every path."""
    left, right = _normalise_path(a), _normalise_path(b)
    if left == "." and right != ".":
        return right
    if right == ".":
        return left
    if left == right or right.startswith(left + "/"):
        return right
    if left.startswith(right + "/"):
        return left
    return None


def overlap_warnings(payload: SpecPayload) -> List[Finding]:
    """Pairs of tasks that declare overlapping `files` with no `depends_on` path between them.

    Advisory only: these never enter `check`, so `ready_to_approve` is unaffected. Imported entries
    and tasks declaring no `files` are never named.
    """
    declared = [t for t in payload.tasks if t.from_ is None and t.files]
    edges = {t.key: list(t.depends_on) for t in payload.tasks}

    def reaches(start: str, goal: str) -> bool:
        seen, todo = set(), [start]
        while todo:
            key = todo.pop()
            for nxt in edges.get(key, []):
                if nxt == goal:
                    return True
                if nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        return False

    warnings: List[Finding] = []
    for i, first in enumerate(declared):
        for second in declared[i + 1 :]:
            shared = next(
                (
                    hit
                    for a in first.files
                    for b in second.files
                    if (hit := paths_overlap(a, b)) is not None
                ),
                None,
            )
            if shared is None or reaches(first.key, second.key) or reaches(second.key, first.key):
                continue
            warnings.append(
                Finding(
                    "unordered_file_overlap",
                    "tasks",
                    f"tasks {first.key!r} and {second.key!r} both declare {shared!r} and neither "
                    "depends_on the other, so they would be built in parallel; chain them with "
                    "depends_on",
                )
            )
    return warnings


def undeclared_files_warnings(payload: SpecPayload) -> List[Finding]:
    """One warning naming every local task that declares no `files`, when there are two or more.

    Advisory only, like `overlap_warnings`, and for the same reason: it never enters `check`. It
    covers the planner that skips `files` entirely, which `overlap_warnings` cannot see (F509).
    Imported entries neither count toward the two nor are named.
    """
    local = [t for t in payload.tasks if t.from_ is None]
    unfiled = [t.key for t in local if not t.files]
    if len(local) < 2 or not unfiled:
        return []
    names = ", ".join(repr(key) for key in unfiled)
    return [
        Finding(
            "undeclared_task_files",
            "tasks",
            f"tasks {names} declare no `files`, so the Hub cannot tell whether they edit the same "
            "path; list the paths each will edit in `files`, and chain tasks that share a path "
            "with depends_on, or they would be built in parallel",
        )
    ]


_TEST_DIRS = {"tests", "test", "__tests__"}


def is_test_path(path: str) -> bool:
    """Whether a repo-relative path is a test by the common conventions: a `tests`/`test`/
    `__tests__` directory, or a `test_*`, `*_test.*`, `*.test.*` or `*.spec.*` file."""
    parts = path.replace(chr(92), "/").strip("/").split("/")
    name = parts[-1]
    stem = name.split(".")[0]
    return (
        any(part in _TEST_DIRS for part in parts[:-1])
        or stem.startswith("test_")
        or stem.endswith("_test")
        or ".test." in name
        or ".spec." in name
    )


def test_only_task_warnings(payload: SpecPayload) -> List[Finding]:
    """Tasks that edit only tests while another local task depends on them (F512).

    That shape is a test written red for a later task to turn green. Approval runs the project's
    checks on the work it would merge, so the first task can never pass them, and lands only by an
    operator override. Advisory, like `overlap_warnings`; a test task nothing depends on (covering
    code that already works) is not this shape and is not named.
    """
    local = [t for t in payload.tasks if t.from_ is None]
    warnings: List[Finding] = []
    for task in local:
        if not task.files or not all(is_test_path(path) for path in task.files):
            continue
        dependents = [t.key for t in local if task.key in t.depends_on]
        if not dependents:
            continue
        names = ", ".join(repr(key) for key in dependents)
        warnings.append(
            Finding(
                "test_only_task",
                "tasks",
                f"task {task.key!r} edits only tests and {names} depends on it, so it is red until "
                "they land and fails the project's checks at approval; put the failing test and "
                "the fix that turns it green in one task",
            )
        )
    return warnings


def reviewer_undeclared_warnings(payload: SpecPayload) -> List[Finding]:
    """A flow-delivered document that names no reviewer, by default or on any task (F508).

    A flow staffs a review from the task's declared reviewer, and failing that from whichever agent
    is free (`scheduler.resolve_reviewer`). A planner on the trial Hub promised a reviewer in the
    design prose and left the field empty, and a leftover stub agent got the review. The Hub cannot
    read the prose, so it says what the fields will do. Advisory, like `overlap_warnings`.
    """
    delivery = payload.delivery
    if delivery is None or delivery.mode != "flow":
        return []
    # A default checker under any of its names (`old-names-still-build`) is a declared one.
    if (
        delivery.checker
        or delivery.reviewer
        or isinstance(delivery.tester, str)
        and delivery.tester
    ):
        return []
    local = [t for t in payload.tasks if t.from_ is None]
    if not local or any(t.checker or t.reviewer for t in local):
        return []
    return [
        Finding(
            "reviewer_undeclared",
            "tasks",
            "neither `delivery.checker` nor any task's `checker` is set, so the flow will give "
            "each check to any free agent; if a particular agent should check, set "
            "`delivery.checker` (or `checker` on a task that needs a different one)",
        )
    ]


def recommended_people_warnings(payload: SpecPayload) -> List[Finding]:
    """A task whose recommended people are missing, unexplained or contradictory (FR-3, FR-5).

    Each declared task is meant to name a builder and a checker with a reason for each. Advisory,
    never a block (approvals are scarce): a missing pick, a pick with no reason, or a checker that
    is the builder draws a warning naming the task. A checker left empty with a reason is the
    one-agent project's answer and is not named. A document naming nobody is warned too: it never
    blocks, and an author who ignores the request entirely is the case the warning exists for.
    """
    local = [t for t in payload.tasks if t.from_ is None]
    warnings: List[Finding] = []
    for task in local:
        checker = task.checker or task.reviewer
        problems: List[str] = []
        if not task.builder:
            problems.append("no recommended builder")
        elif not (task.builder_reason or "").strip():
            problems.append("a builder with no reason")
        if not checker:
            if not (task.checker_reason or "").strip():
                problems.append("no recommended checker (leave it empty only with a reason)")
        elif not (task.checker_reason or "").strip():
            problems.append("a checker with no reason")
        if checker and task.builder and checker == task.builder:
            problems.append(f"{checker!r} as both builder and checker, which cannot be carried out")
        if problems:
            warnings.append(
                Finding(
                    "recommended_people",
                    "tasks",
                    f"task {task.key!r} has " + "; ".join(problems),
                )
            )
    return warnings


#: The fewest words a slice's `done` can state an outcome in. Real agents read the field as a status
#: and wrote "false", then "no" (F502); a list of such words is never complete, a sentence is the test.
_OUTCOME_WORDS = 3

#: Where a field written in the wrong place belongs, for the misplacements authors actually make.
_BELONGS = {
    ("requirement", "acceptance_criteria"): (
        "acceptance criteria go in the top-level acceptance_criteria[], each naming this "
        "requirement's key in `requirement`"
    ),
}


def _unknown_field_findings(payload: SpecPayload) -> List[Finding]:
    """Fields a part does not define (F502).

    The schema keeps unknown fields so a rewrite loses nothing, so a field written in the wrong
    place is stored and never read: a real agent nested its criteria under each requirement and was
    then told there were none. A later schema version is refused at validation, so anything unknown
    here was written for this one.
    """
    findings: List[Finding] = []
    parts = (
        ("requirements", "requirement", payload.requirements),
        ("acceptance_criteria", "acceptance criterion", payload.acceptance_criteria),
        ("tasks", "task", payload.tasks),
        ("slices", "slice", payload.slices),
    )
    for collection, singular, items in parts:
        for index, item in enumerate(items):
            for name in sorted(item.model_extra or {}):
                belongs = _BELONGS.get((singular, name))
                findings.append(
                    Finding(
                        "unknown_field",
                        f"{collection}[{index}].{name}",
                        f"{name!r} is not a field of a {singular}, so nothing reads it"
                        + (f"; {belongs}" if belongs else ""),
                    )
                )
    return findings


def _roadmap_link_findings(
    payload: SpecPayload, roadmaps: Mapping[str, RoadmapState]
) -> List[Finding]:
    """A slice document is approvable only once its roadmap is approved and holds its slice.

    Both block at approval, unlike `import_not_approved`: a slice of a roadmap that has been
    reopened waits for it to be approved again.
    """
    assert payload.roadmap is not None
    path, key = payload.roadmap.document, payload.roadmap.slice
    state = roadmaps.get(path)
    if state is None or state.phase != "approved":
        where_it_is = "is not a roadmap of this project" if state is None else f"is {state.phase}"
        return [
            Finding(
                "roadmap_not_approved",
                "roadmap",
                f"names roadmap {path!r}, which {where_it_is}; a slice is approved only once "
                "its roadmap is approved",
            )
        ]
    if key not in state.slice_keys:
        return [
            Finding(
                "roadmap_slice_unknown",
                "roadmap.slice",
                f"names slice {key!r}, which roadmap {path!r} does not hold (its slices: "
                f"{', '.join(state.slice_keys) or 'none'})",
            )
        ]
    # The roadmap's questions waiting for this slice, until this document restates them (F573).
    carried = {_question_text(q.question) for q in payload.open_questions}
    return [
        Finding(
            "roadmap_question_for_slice",
            "open_questions",
            f"roadmap {path!r} left this question for slice {key!r}: {question!r}. Carry it into "
            "this document's open questions, and answer it there",
        )
        for question in state.slice_questions.get(key, ())
        if _question_text(question) not in carried
    ]


def _question_text(text: str) -> str:
    """A question's text for matching: a question has no key, so its words are its identity."""
    return " ".join(text.split()).casefold()
