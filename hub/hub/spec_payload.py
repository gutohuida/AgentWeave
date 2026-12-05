"""The specification payload — what an agent submits, and what the Hub validates.

The agent emits structured data; the Hub renders the document. This module owns
the shape of that data, and it is deliberately the *only* statement of it on the
Hub side: the format contract used to be 713 lines of prose conventions carried
in every model's context on every turn, and it is now a schema the model is
shown by the tool protocol and cannot violate without a field-level error.

Two distinctions run through this file and are easy to lose:

**Shape versus completeness.** Validation here answers "is this a well-formed
payload?" — types, enums, referential integrity. It does *not* answer "is this
document finished?" A document being written is incomplete by definition, and
refusing to store it would make the explore phase impossible. Completeness is
reported on every save and by the operator's Check, and decided at approval,
where being incomplete is what the check is for.

**Keys versus identifiers.** The agent supplies a `key` per requirement: a
stable handle, scoped to this document, that never appears in a link. The Hub
mints the public identifier (`FR-1`) and maps it to that key. Rewording a
requirement or moving it keeps its key, and therefore its identifier; a key that
disappears retires its identifier permanently. An identifier supplied by an
agent is ignored — the agent chooses correlation, never identity.
"""

from __future__ import annotations

import json
import posixpath
import re
from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal, Mapping, Optional, Set, Tuple

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

# The contract is versioned rather than final. Gates and traceability have not
# yet stated their requirements on it, so freezing it now would ship a schema
# unable to express what they need and force every existing document to be
# migrated. Unknown fields survive a round trip precisely so a later change can
# add them to documents authored before they existed.
SCHEMA_VERSION = 1

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
# A vault fact id, as `vault.py` mints one. Restated, not imported: this module imports no Hub
# state, and the two must change together.
FACT_ID_RE = re.compile(r"^fct-[0-9a-f]{12}$")
_ABSOLUTE_PATH_RE = re.compile(r"^([/\\]|[A-Za-z]:)")


def fold_path(path: str) -> str:
    """A declared repo-relative path with every spelling folded: backslashes, './', doubled
    slashes and '..' resolved; '.' is the repository root. A result starting '..' climbs out."""
    folded = posixpath.normpath(path.strip().replace("\\", "/"))
    return folded.lstrip("/") if folded != "/" else "."


MODALS = ("MUST", "SHOULD", "MAY", "SHALL")
KINDS = ("baseline", "system-map", "roadmap", "change-spec", "capability")


class PayloadError(ValueError):
    """A payload that cannot be stored, with the field that made it so.

    The field path is the point. A refusal the author cannot act on produces a
    retry loop, which is the failure mode the prose contract had.
    """

    def __init__(self, message: str, *, field: str = "") -> None:
        self.field = field
        super().__init__(f"{field}: {message}" if field else message)


class _Part(BaseModel):
    # Unknown fields are kept, not rejected. This is the mechanism behind the
    # forward-compatibility requirement: a document written under a later schema
    # can be read and rewritten here without losing what this version cannot
    # name.
    #
    # populate_by_name lets a field with an alias (`Task.from_`, aliased to the
    # reserved word `from`) also be constructed by its Python name — the raw
    # payload always uses the alias, but code building a Task directly (tests,
    # materialisation) should not have to fight the keyword.
    model_config = ConfigDict(extra="allow", populate_by_name=True)


class Requirement(_Part):
    key: str = Field(
        description="Stable handle for this requirement, unique within the document. Lowercase, hyphenated. Keep it across rewordings — it is how the requirement's permanent identifier survives an edit. It is not the identifier and never appears in a link."
    )
    statement: str = Field(
        description="What the system does, observable from outside. Specific enough to be wrong: 'a search returns within 200ms for a corpus under 10k documents', not 'the system is fast'."
    )
    modal: str = Field(
        description="The obligation this requirement carries: MUST, SHOULD, MAY, or SHALL. A requirement with no modal obligation cannot be satisfied or violated."
    )
    rationale: Optional[str] = Field(
        default=None,
        description="Why the rule exists, when that is not obvious. A rule with a stated reason survives contact with an edge case nobody listed; a bare rule gets argued away.",
    )
    party: Optional[str] = Field(
        default=None,
        description="'producer' for what a sender may emit, 'consumer' for what a receiver must do with it. Collapsing the two hides which side of a boundary a defect is on.",
    )
    facts: Optional[List[str]] = Field(
        default=None,
        description="The vault facts this requirement rests on, by id (fct- followed by 12 hex characters): cite only ids you found with vault_search or read with vault_read. Cite the fact rather than quoting it, so that when a newer source contradicts it, or it is corrected, this requirement carries a warning on its spec page. Leave it out when nothing in the vault backs the requirement.",
    )


class AcceptanceCriterion(_Part):
    key: str = Field(description="Stable handle for this criterion, unique within the document.")
    requirement: str = Field(
        description="The key of the requirement this criterion demonstrates. Every requirement needs at least one before the document is ready to approve."
    )
    given: str = Field(description="The starting state.")
    when: str = Field(description="The event or action.")
    then: str = Field(
        description="The observable outcome. Binary — it either happened or it did not."
    )
    how_to_check: Optional[str] = Field(
        default=None,
        description="How to check it: the command, test, drive step or manual action that shows the outcome.",
    )
    checked_by: Optional[Literal["agent", "operator"]] = Field(
        default=None,
        description="'agent' when an agent can check it unaided, 'operator' when only the operator can.",
    )
    guard: Optional[bool] = Field(
        default=None,
        description="True when this criterion guards behaviour the code already has (it must keep holding, and passes before the build). An acceptance drive's check for a guard criterion is not required to fail on the pre-build code; every other check still is.",
    )
    # How an acceptance drive shows the behaviour (`specs-catch-missing-refresh-paths-...` D2). Like
    # how_to_check they say how it is shown, not what it is, so no digest reads them. The two
    # numbers are kept as written: Check warns on a value that is not a number above zero, which a
    # coerced field would hide.
    drive: Optional[bool] = Field(
        default=None,
        description="True when this criterion is the acceptance drive's check (the drive task's requirements also carry unit-test criteria, which leave it unset). A drive criterion states runs_on and if_cannot_run.",
    )
    runs_on: Optional[str] = Field(
        default=None,
        description="Where the drive runs: which running instance of the product it uses (its own throwaway instance on a reserved port, say), never one somebody is using.",
    )
    if_cannot_run: Optional[str] = Field(
        default=None,
        description="What the run does when it cannot run there (the instance cannot start, a model cannot be reached): for example end by reporting the criterion cannot be satisfied, with no retry.",
    )
    stages: Optional[List["DriveStage"]] = Field(
        default=None,
        description="Every stage the drive expects to observe, in order, legitimate brief ones included, each with the shortest time it lasts. A stage must last at least twice sample_every_seconds, or it can fall between two samples.",
    )
    sample_every_seconds: Optional[Any] = Field(
        default=None,
        description="How often the drive samples, in seconds: a number greater than zero. Needed when stages are listed.",
    )


class DriveStage(_Part):
    """One stage an acceptance drive observes (`stages`)."""

    name: str = Field(description="The stage as the drive observes it.")
    min_seconds: Optional[Any] = Field(
        default=None,
        description="The shortest time the stage lasts, in seconds: a number greater than zero, at least twice the criterion's sample_every_seconds.",
    )


AcceptanceCriterion.model_rebuild()

#: A criterion's optional fields saying how it is checked, none of them read by a digest: stored
#: only when set, and returned by a read only when set, so a resubmitted read keeps them (F452).
DRIVE_FIELDS = ("drive", "runs_on", "if_cannot_run", "stages", "sample_every_seconds")
CRITERION_CHECK_FIELDS = ("how_to_check", "checked_by", "guard", *DRIVE_FIELDS)


def drive_lines(criterion: Mapping[str, Any]) -> List[str]:
    """A criterion's drive fields as the lines a reader is shown beside its check, in field order;
    none for a criterion that sets none of them, so such a criterion reads as before."""
    lines: List[str] = []
    if criterion.get("drive") is True:
        lines.append("Acceptance drive: yes")
    for key, label in (("runs_on", "Runs on"), ("if_cannot_run", "If it cannot run")):
        if isinstance(criterion.get(key), str) and criterion[key].strip():
            lines.append(f"{label}: {criterion[key].strip()}")
    stages = criterion.get("stages")
    if isinstance(stages, list) and stages:
        named = []
        for stage in stages:
            if not isinstance(stage, Mapping):
                continue
            least = stage.get("min_seconds")
            named.append(
                f"{stage.get('name')} (at least {least} s)"
                if least is not None
                else f"{stage.get('name')} (no minimum)"
            )
        lines.append("Stages: " + ", ".join(named))
    if criterion.get("sample_every_seconds") is not None:
        lines.append(f"Samples every: {criterion['sample_every_seconds']} s")
    return lines


class ImportedFrom(_Part):
    """Where an imported task entry (`Task.from_`) actually lives."""

    document: str = Field(
        description="Path of the document that owns this task. It must be approved: a task cannot import work from a document nobody has signed off on, and until it is, the imported dependency names nothing a reader or an approver can rely on."
    )
    key: str = Field(description="The task's key within that document.")


class PoolEntry(_Part):
    """One entry of a profile's pool, as a task recommends it for its builder or checker
    (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-its-pool`, FR-5)."""

    runner_id: str = Field(
        max_length=64,
        description="The project runner (CLI, model and flags) to run on, by its id as Settings → Runners and the agents API's `pool` name it.",
    )
    effort: Optional[str] = Field(
        default=None,
        max_length=32,
        description="The reasoning effort, as the model catalog names it ('high'); empty leaves it to the CLI. Part of the entry: 'Opus high' and 'Opus medium' are two entries.",
    )
    reason: Optional[str] = Field(
        default=None,
        max_length=500,
        description="One sentence on why this model suits this task. The operator reads it when they build.",
    )


class Task(_Part):
    key: str = Field(description="Stable handle for this task, unique within the document.")
    title: str = Field(
        default="",
        max_length=200,
        description="What a task board should call this, in a few words. Optional: without it a name is derived from the description, which reads as prose rather than as a name.",
    )
    description: str = Field(
        default="",
        description="One concrete unit of work, not 'build the whole thing'. Required for a task declared here; leave it blank on an imported entry (see `from`), whose work is described in the document that owns it.",
    )
    requirements: List[str] = Field(
        default_factory=list,
        description="Keys of the requirements this task satisfies. At least one for a task declared here — a task tracing to nothing is work nobody asked for. Left empty on an imported entry (see `from`), whose requirements belong to the document that owns it.",
    )
    depends_on: List[str] = Field(
        default_factory=list,
        description="Keys of sibling tasks in THIS document — local only — that must be approved before this one may start. An imported entry (see `from`) is named the same way once declared, so it can be depended on like any other sibling. This is where ordering gets taught, the same place decomposition is.",
    )
    files: List[str] = Field(
        default_factory=list,
        description="Repo-relative paths this task expects to edit. A directory covers every path beneath it. Two tasks whose files overlap and that are not ordered by `depends_on` draw a warning on submission. Optional.",
    )
    from_: Optional[ImportedFrom] = Field(
        default=None,
        alias="from",
        description="Set only on an imported entry: names an existing task in another, approved document instead of declaring new work here. An imported entry resolves to that task and never creates one — it exists so a sibling's `depends_on` can name it.",
    )
    reviewer: Optional[str] = Field(
        default=None,
        description="Agent name this task's completion should be reviewed by, resolved against the roster when the task is claimed for review. Optional: an author writing a document has no way to know which agents exist on the machine that will run it, so an unresolvable name is kept rather than refused — resolution falls back to whatever the reviewing mechanism does when none is named or none resolves.",
    )
    builder: Optional[str] = Field(
        default=None,
        max_length=32,
        description="Agent name that should build this task (F1046). Applied when a build starts, not at approval: an open agent of that name becomes the task's assignee unless the operator chose another in the Build dialog. Optional, and kept rather than refused when it names no agent, for the reason `reviewer` is: the start's response names it as unresolved and the task waits for the driver to hand it out.",
    )
    builder_is_preference: bool = Field(
        default=False,
        description="True when `builder` is a preference: if that agent is busy when the task could start, the flow may give it to another free builder. Leave false for hazardous work (migrations, live data, security), which then waits for its named builder.",
    )
    checker: Optional[str] = Field(
        default=None,
        max_length=32,
        description="Agent name that checks this task once it is built: the one agent who both tests it and records its verdict (`one-checker`). Optional: empty means the document's default checker (`delivery.checker`). Replaces the task's `reviewer`, which an older document may still name and which is read as its checker; naming both, differently, is refused.",
    )
    builder_reason: Optional[str] = Field(
        default=None,
        max_length=500,
        description="One sentence on why `builder` is recommended, in terms of that agent's model cost and performance and this task's complexity. The operator reads it beside the task's row when they build.",
    )
    checker_reason: Optional[str] = Field(
        default=None,
        max_length=500,
        description="One sentence on why `checker` is recommended, in the same terms. With a single open agent `checker` is left empty and this says why.",
    )
    builder_entry: Optional[PoolEntry] = Field(
        default=None,
        description="The pool entry (runner and optional effort) the builder should run this task on (FR-5). Optional: empty runs on the builder's default. One that is not in the builder's pool is kept and draws a warning, since the pool may be edited before Build; at Build it is offered only when it is in the pool.",
    )
    checker_entry: Optional[PoolEntry] = Field(
        default=None,
        description="The pool entry the checker should check this task on, as `builder_entry` is for the builder.",
    )


class Algorithm(_Part):
    name: str = Field(description="What this procedure is called.")
    steps: List[str] = Field(
        description="Ordered steps. Conditional or multi-step behaviour belongs here rather than in a paragraph, where the order is guessed at."
    )


class Scope(_Part):
    in_scope: List[str] = Field(default_factory=list, description="What this document covers.")
    non_goals: List[str] = Field(
        default_factory=list,
        description="What it deliberately does not cover. A non-goal prevents more rework than a goal creates, and omission is not a non-goal — it is silence.",
    )


class Evidence(_Part):
    checked: List[str] = Field(
        default_factory=list,
        description="Tests, contracts, fixtures, migrations and configuration inspected, and what each helps validate.",
    )
    limits: List[str] = Field(
        default_factory=list,
        description="Behaviour that is untested, inferred, or contradictory. A green suite says the code satisfies the tests that exist — not that the tests correspond to the requirements.",
    )


#: The choices of a recommended build a reason may be given for (`recommend-a-build`).
BUILD_CHOICES = (
    "mode",
    "agent",
    "builder",
    "checker",
    "reviewer",
    "tester",
    "stop",
    "cron",
    # `a-build-has-a-driver-a-level-and-its-people`: the build's own settings.
    "driver",
    "level",
    "builders",
    "reviewers",
    "lead",
    "cap",
    "landing",
)


class Delivery(_Part):
    """The recommended build: how a change-spec document's tasks get worked once it is built.

    The spec recommends; the operator decides when they press Build or Approve and build, which
    open with this filled in (`exploring-ends-at-an-approved-plan`, FR-10). Approval itself starts
    nothing.

    Optional, and deliberately not required by this schema (D1): a required field would make
    every document stored before this change, and every read of one, fail validation. Whether a
    document *must* answer this before it is approved is a completeness question, checked at the
    transition instead (`spec_completeness.py`).
    """

    mode: Literal["flow", "none"] = Field(
        description="'flow' to have the Hub keep working this document's tasks once it is built, one at a time as their prerequisites clear; 'none' to leave them on the board only."
    )
    builder: Optional[str] = Field(
        default=None,
        max_length=32,
        description="The default builder (`one-checker`): who builds every task that names no `builder` of its own, by name. Empty: the flow's `agent`.",
    )
    checker: Optional[str] = Field(
        default=None,
        max_length=32,
        description="The default checker (`one-checker`): who checks every task that names no `checker` of its own, by name; the checker both tests the work and records its verdict. Replaces `reviewer` and `tester`, which an older document may still name: its tester, else its reviewer, is read as its default checker. Naming `checker` beside a different `reviewer` or `tester` is refused.",
    )
    agent: Optional[str] = Field(
        default=None,
        max_length=32,
        description="Recommended agent for the flow, by name. The operator can choose another when they build it, or replace a stale name.",
    )
    reviewer: Optional[str] = Field(
        default=None,
        max_length=32,
        description="The agent that reviews every task whose own `reviewer` is empty, by name. A name that is not an open agent stops the review rather than giving it to someone else. Empty: any free agent reviews.",
    )
    tester: Optional[Literal[False] | Annotated[str, StringConstraints(max_length=32)]] = Field(
        default=None,
        description="Who tests each finished task by driving the running product, by name; tests every task whose own `reviewer` is empty, ahead of `reviewer`. Empty: testing is on and the reviewer (or any free agent) tests. false: no testing, review only.",
    )
    stop_when_queue_empties: bool = Field(
        default=False,
        description="Stop the flow once its queue has nothing left to work.",
    )
    stop_at: Optional[str] = Field(
        default=None,
        description="ISO-8601 timestamp, carrying a timezone, after which the flow stops. A flow needs at least one stop condition.",
    )
    cron: str = Field(
        default="*/5 * * * *",
        max_length=128,
        description="How often the flow checks its queue for work, as a five-field cron expression.",
    )
    # --- the build's settings (`a-build-has-a-driver-a-level-and-its-people`) ---
    driver: Optional[Literal["flow", "lead", "hand"]] = Field(
        default=None,
        description="Who hands out the work: 'flow' (the Hub's flow), 'lead' (a lead agent), or 'hand' (nobody; the tasks wait on the board). Empty: 'flow' when mode is flow, else 'hand'.",
    )
    level: Optional[Literal["fast", "reviewed", "gated"]] = Field(
        default=None,
        description="The gate level: 'fast' (the builder or the lead approves, no reviewer), 'reviewed' (anyone but the builder approves; missing evidence is reported), 'gated' (approval waits for accepted evidence per requirement). Checks hold at every level.",
    )
    builders: List[Annotated[str, StringConstraints(max_length=32)]] = Field(
        default_factory=list,
        description="The agents fresh work may go to, by name. Empty: any free agent.",
    )
    reviewers: List[Annotated[str, StringConstraints(max_length=32)]] = Field(
        default_factory=list,
        description="The agents reviews may go to, by name. Empty: any free agent but the builder.",
    )
    lead: Optional[str] = Field(
        default=None,
        max_length=32,
        description="With driver 'lead': the agent that hands out the work and is briefed as it moves.",
    )
    budget_cap_usd: Optional[float] = Field(
        default=None,
        gt=0,
        description="The most this build may spend, in API-equivalent US dollars; no new turn is handed out once it is reached.",
    )
    landing: Optional[Literal["main", "nowhere"]] = Field(
        default=None,
        description="Where approved work lands: 'main' (the project's main branch, the default) or 'nowhere'.",
    )
    reasons: Dict[str, Annotated[str, StringConstraints(max_length=500)]] = Field(
        default_factory=dict,
        description="Why each choice is recommended, one sentence per choice, keyed by the choice: "
        + ", ".join(BUILD_CHOICES)
        + ". The operator reads them when they build it.",
    )

    @field_validator("reasons")
    @classmethod
    def _reasons_name_choices(cls, value: Dict[str, str]) -> Dict[str, str]:
        unknown = sorted(set(value) - set(BUILD_CHOICES))
        if unknown:
            raise ValueError(
                f"reasons are given for the build's choices ({', '.join(BUILD_CHOICES)}); "
                f"{', '.join(unknown)} is not one"
            )
        return value


class AlreadyBuilt(_Part):
    """Intake's answer to "is this work already built?" (`already-built-at-intake`)."""

    built: bool = Field(description="True when the work this document describes already exists.")
    commits: List[Annotated[str, StringConstraints(max_length=64)]] = Field(
        default_factory=list,
        max_length=20,
        description="The commits on the main branch that hold it, when it is built. Approval then offers to close the document's tasks as already built against them.",
    )
    note: str = Field(default="", max_length=2000, description="Anything the answer needs said.")


class OpenQuestion(_Part):
    question: str = Field(description="Something genuinely undecided.")
    resolved: bool = Field(
        default=False,
        description="Whether it has been answered. Approving with an unresolved question is allowed but warns (`unresolved_question`) — a guess written in the voice of a requirement is indistinguishable from a decision, so answer it first where you can.",
    )
    slice: Optional[str] = Field(
        default=None,
        description="On a roadmap only: the key of the slice whose change document answers this question. It then waits for that slice instead of warning here, and the slice's document is asked to carry it into its own open questions.",
    )


class Slice(_Part):
    """One slice of a roadmap: an outcome specified later, in a change document of its own."""

    key: str = Field(
        description="Stable handle for this slice, unique within the roadmap: lowercase letters, digits and hyphens. A slice's change document names it."
    )
    title: str = Field(description="What the slice delivers, in a few words.")
    intent: str = Field(
        default="", description="The outcome the operator could see working once it is built."
    )
    done: str = Field(
        default="",
        description="A sentence: the outcome that shows the slice is finished — not whether it is finished yet.",
    )
    builds_after: List[str] = Field(
        default_factory=list,
        description="Keys of the slices of this roadmap it builds on.",
    )

    @field_validator("done", mode="before")
    @classmethod
    def _done_is_a_criterion(cls, value: Any) -> Any:
        # F502: real agents sent `done: false` (a status) and then the string "no".
        if isinstance(value, bool):
            raise ValueError(
                "done is the outcome that shows the slice is finished, written as a sentence, "
                "not whether it is finished yet"
            )
        return value


class RoadmapLink(_Part):
    """The roadmap slice a change document specifies."""

    document: str = Field(description="The roadmap's path.")
    slice: str = Field(description="The key of the roadmap slice this document specifies.")


class CreatedCapability(_Part):
    """A capability a change will create, named by its title until it exists."""

    title: str = Field(description="The new capability's title.")


class CapabilityLink(_Part):
    """The capabilities a change document changes (`a-change-names-the-capabilities-it-changes`)."""

    changes: List[str] = Field(
        default_factory=list,
        description="Paths of the project's current capability documents this change changes.",
    )
    creates: List[CreatedCapability] = Field(
        default_factory=list,
        description="Capabilities this change will create, each by title.",
    )


class SpecPayload(_Part):
    """What `submit_spec_document` accepts."""

    schema_version: int = Field(
        description=f"The payload contract version. Currently {SCHEMA_VERSION}."
    )
    kind: str = Field(description="One of: baseline, system-map, roadmap, change-spec, capability.")
    title: str = Field(description="The document's title.")
    tag: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=24,
        description="A short name (at most 24 characters, unique in the project) that task cards "
        "show for this spec. Optional: without one the Hub derives it from the title.",
    )
    summary: str = Field(default="", description="One paragraph: what this changes and why.")
    problem: str = Field(default="", description="What hurts today, who it affects, and why now.")
    scope: Scope = Field(default_factory=Scope)
    requirements: List[Requirement] = Field(default_factory=list)
    acceptance_criteria: List[AcceptanceCriterion] = Field(default_factory=list)
    tasks: List[Task] = Field(default_factory=list)
    algorithms: List[Algorithm] = Field(default_factory=list)
    design: str = Field(
        default="",
        description="How it will be built, and the decisions with their reasoning. Requirements stay free of this so they survive an implementation change.",
    )
    evidence: Evidence = Field(default_factory=Evidence)
    lifecycle: str = Field(
        default="",
        description="Whether this updates a living document, records a one-off change, or needs a stated reconciliation after implementation.",
    )
    open_questions: List[OpenQuestion] = Field(default_factory=list)
    delivery: Optional[Delivery] = Field(
        default=None,
        description="The recommended build: how this document's tasks get worked once the operator builds it. Only meaningful on a change-spec document; asked for at the build step, not required by this schema.",
    )
    already_built: Optional[AlreadyBuilt] = Field(
        default=None,
        description="Whether the work is already built, and at which commits. Asked at intake, on a change-spec document.",
    )
    slices: List[Slice] = Field(
        default_factory=list,
        description="A roadmap's slices, in the order they are built. Only on a roadmap document.",
    )
    roadmap: Optional[RoadmapLink] = Field(
        default=None,
        description="The roadmap slice this change document specifies, when it is one.",
    )
    capabilities: Optional[CapabilityLink] = Field(
        default=None,
        description="The existing capabilities this change document changes, and any new one it "
        "creates. Only on a change-spec document, and on a system-map document `creates` alone: "
        "the capability titles the map proposes.",
    )


def _field_path(location: tuple) -> str:
    parts: List[str] = []
    for item in location:
        parts.append(f"[{item}]" if isinstance(item, int) else (f".{item}" if parts else str(item)))
    return "".join(parts)


def _duplicate(values: List[str]) -> Optional[str]:
    seen = set()
    for value in values:
        if value in seen:
            return value
        seen.add(value)
    return None


def _check_kind_shape(payload: SpecPayload) -> None:
    """The per-kind rules (C1a D1): what a roadmap may carry, and where slices and the link go.

    Refusals rather than completeness findings, because the shape is wrong whatever the phase. A
    roadmap's requirements and tasks live in its slices' change documents, written one at a time.
    """
    if payload.kind != "roadmap":
        if payload.slices:
            raise PayloadError(
                "slices belong on a roadmap document; a change document names the roadmap slice "
                "it specifies with `roadmap` instead",
                field="slices",
            )
    else:
        for field, items in (
            ("requirements", payload.requirements),
            ("acceptance_criteria", payload.acceptance_criteria),
            ("tasks", payload.tasks),
        ):
            if items:
                raise PayloadError(
                    f"a roadmap carries no {field}: they belong in the slice's change document, "
                    "written when that slice is next",
                    field=field,
                )
        if payload.roadmap is not None:
            raise PayloadError(
                "a roadmap does not name a roadmap slice; only a change document does",
                field="roadmap",
            )
    if payload.capabilities is not None:
        check_capability_link(payload.capabilities, kind=payload.kind)
    if payload.roadmap is not None and payload.kind != "change-spec":
        raise PayloadError(
            "only a change document names the roadmap slice it specifies", field="roadmap"
        )

    keys = [s.key for s in payload.slices]
    for index, key in enumerate(keys):
        if not KEY_RE.match(key):
            raise PayloadError(
                "key must be lowercase letters, digits and hyphens, up to 64 characters",
                field=f"slices[{index}].key",
            )
    duplicate = _duplicate(keys)
    if duplicate is not None:
        raise PayloadError(f"duplicate slice key {duplicate!r}", field="slices")
    for index, item in enumerate(payload.slices):
        for position, after in enumerate(item.builds_after):
            if after == item.key or after not in keys:
                raise PayloadError(
                    f"builds after {after!r}, which is not another slice of this roadmap",
                    field=f"slices[{index}].builds_after[{position}]",
                )


#: Fields `spec_reading.requirement_view` adds to a requirement. The Hub owns them (identity lives in
#: `aw_identity`), so a submission carrying them back is a read being resubmitted, never an edit.
READ_VIEW_FIELDS = ("identifier", "state", "anchor")


def check_capability_link(link: CapabilityLink, *, kind: str = "change-spec") -> None:
    """The link's shape: on a change, or `creates` alone on a system map (the titles it proposes,
    `a-project-with-no-specs-is-offered-a-start` FR-12); no empty or repeated entry. Whether each
    path names a current capability of the project is the save's question
    (`spec_capability_links`)."""
    if kind == "system-map":
        if link.changes:
            raise PayloadError(
                "a system map proposes capabilities in `capabilities.creates`; only a change "
                "document names the capabilities it changes",
                field="capabilities",
            )
    elif kind != "change-spec":
        raise PayloadError(
            "only a change document names the capabilities it changes, and a system map the "
            "ones it proposes",
            field="capabilities",
        )
    for index, path in enumerate(link.changes):
        if not path.strip():
            raise PayloadError(
                "names an empty capability path", field=f"capabilities.changes[{index}]"
            )
    duplicate = _duplicate([path.strip() for path in link.changes])
    if duplicate is not None:
        raise PayloadError(f"names {duplicate} twice", field="capabilities.changes")
    for index, created in enumerate(link.creates):
        if not created.title.strip():
            raise PayloadError(
                "a capability to create needs a title", field=f"capabilities.creates[{index}].title"
            )
    duplicate = _duplicate([created.title.strip().casefold() for created in link.creates])
    if duplicate is not None:
        raise PayloadError(
            f"creates a capability titled {duplicate!r} twice", field="capabilities.creates"
        )


def _is_criterion(value: Any) -> bool:
    return isinstance(value, dict) and all(
        isinstance(value.get(part), str) for part in ("key", "given", "when", "then")
    )


def _lift_read_view(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Accept what `read_spec_document` returns as a submission, without losing anything (F452).

    The read nests each requirement's criteria under it, adds the Hub's identifier, state and
    anchor, and lists retired requirements (no statement). Resubmitted as-is, the nested criteria
    were kept as unknown extras and the flat list was empty, so every criterion was deleted.

    Here nested criteria join the flat list under their requirement's key, the read-only fields are
    dropped, and a retired requirement is left out, since the document no longer declares it. A
    nested criterion that disagrees with a flat one of the same key, or names another requirement,
    is refused; so is a truncated read, whose cut criteria would be saved as deleted.
    """
    requirements = raw.get("requirements")
    if not isinstance(requirements, list) or not any(
        isinstance(r, dict) and ("acceptance_criteria" in r or "identifier" in r)
        for r in requirements
    ):
        return raw

    flat = raw.get("acceptance_criteria")
    criteria: List[Any] = list(flat) if isinstance(flat, list) else []
    by_key = {c.get("key"): c for c in criteria if isinstance(c, dict)}
    kept: List[Any] = []
    for index, requirement in enumerate(requirements):
        if not isinstance(requirement, dict):
            kept.append(requirement)
            continue
        where = f"requirements[{index}]"
        if requirement.get("section_truncated"):
            raise PayloadError(
                "this requirement comes from a truncated read; resubmitting it would delete what "
                "the read cut. Read it whole (read_spec_document with identifiers=) and submit that",
                field=f"{where}.section_truncated",
            )
        if requirement.get("state") == "retired":
            continue
        requirement = {k: v for k, v in requirement.items() if k not in READ_VIEW_FIELDS}
        nested = requirement.get("acceptance_criteria")
        if not isinstance(nested, list) or not all(_is_criterion(c) for c in nested):
            # Not the read's shape (F502: an agent invented its own). Left where it is, so the
            # completeness check can say the field is not read and where criteria go.
            kept.append(requirement)
            continue
        del requirement["acceptance_criteria"]
        for criterion in nested:
            # A read's confirmation is the Hub's record beside the document, not part of it (D1).
            criterion = {k: v for k, v in criterion.items() if k != "confirmation"}
            named = criterion.setdefault("requirement", requirement.get("key"))
            if named != requirement.get("key"):
                raise PayloadError(
                    f"criterion {criterion.get('key')!r} is nested under {requirement.get('key')!r} "
                    f"but names requirement {named!r}",
                    field=f"{where}.acceptance_criteria",
                )
            existing = by_key.get(criterion.get("key"))
            if existing is None:
                by_key[criterion.get("key")] = criterion
                criteria.append(criterion)
            elif existing != criterion:
                raise PayloadError(
                    f"criterion {criterion.get('key')!r} appears nested under "
                    f"{requirement.get('key')!r} and in acceptance_criteria with different content; "
                    "give it once",
                    field=f"{where}.acceptance_criteria",
                )
        kept.append(requirement)
    return {**raw, "requirements": kept, "acceptance_criteria": criteria}


def validate_payload(raw: Any) -> SpecPayload:
    """Parse and check a submitted payload, or raise `PayloadError` naming the field.

    Checks shape and referential integrity only. Whether the document is
    *finished* is the transition's question, not this one.
    """
    if not isinstance(raw, dict):
        raise PayloadError("payload must be an object", field="")
    raw = _lift_read_view(raw)
    # The stored file's Hub block (`spec_documents.HUB_FIELD`): the row's phase, rigor, step and
    # size. Refused rather than overwritten, so a submission cannot look as if it set them.
    if "hub" in raw:
        raise PayloadError(
            "'hub' is the Hub's own block in the stored file, not a payload field; drop it",
            field="hub",
        )

    # Stated before anything else, and by name. A missing version reported as a
    # downstream type error sends the author to fix the wrong thing.
    if "schema_version" not in raw:
        raise PayloadError(
            f"payload must declare schema_version (this Hub speaks {SCHEMA_VERSION})",
            field="schema_version",
        )
    if raw["schema_version"] != SCHEMA_VERSION:
        raise PayloadError(
            f"unsupported schema_version {raw['schema_version']!r}; this Hub speaks {SCHEMA_VERSION}",
            field="schema_version",
        )

    try:
        payload = SpecPayload.model_validate(raw)
    except ValidationError as exc:
        errors = exc.errors()
        message = "; ".join(f"{_field_path(e['loc'])}: {e['msg']}" for e in errors)
        err = PayloadError(message, field="")
        err.field = _field_path(errors[0]["loc"])
        raise err from exc

    if payload.kind not in KINDS:
        raise PayloadError(f"kind must be one of {', '.join(KINDS)}", field="kind")
    if not payload.title.strip():
        raise PayloadError("title must not be empty", field="title")

    _check_kind_shape(payload)

    for index, requirement in enumerate(payload.requirements):
        where = f"requirements[{index}]"
        if not KEY_RE.match(requirement.key):
            raise PayloadError(
                "key must be lowercase letters, digits and hyphens, up to 64 characters",
                field=f"{where}.key",
            )
        if requirement.modal not in MODALS:
            raise PayloadError(f"modal must be one of {', '.join(MODALS)}", field=f"{where}.modal")
        if requirement.party is not None and requirement.party not in ("producer", "consumer"):
            raise PayloadError("party must be 'producer' or 'consumer'", field=f"{where}.party")
        if requirement.facts is not None:
            wrong = [fact for fact in requirement.facts if not FACT_ID_RE.match(fact)]
            if wrong:
                raise PayloadError(
                    "facts must list vault fact ids, fct- followed by 12 hex characters, read "
                    f"with vault_search or vault_read; not {wrong[0]!r}",
                    field=f"{where}.facts",
                )

    requirement_keys = [r.key for r in payload.requirements]
    duplicate = _duplicate(requirement_keys)
    if duplicate is not None:
        raise PayloadError(f"duplicate requirement key {duplicate!r}", field="requirements")
    known = set(requirement_keys)

    # A reference to a requirement that is not in the document is malformed, not
    # merely incomplete — nothing later can resolve it.
    for index, criterion in enumerate(payload.acceptance_criteria):
        if criterion.requirement not in known:
            raise PayloadError(
                f"names requirement {criterion.requirement!r}, which this document does not define",
                field=f"acceptance_criteria[{index}].requirement",
            )

    for index, task in enumerate(payload.tasks):
        for position, key in enumerate(task.requirements):
            if key not in known:
                raise PayloadError(
                    f"names requirement {key!r}, which this document does not define",
                    field=f"tasks[{index}].requirements[{position}]",
                )

    for index, task in enumerate(payload.tasks):
        for position, path in enumerate(task.files):
            if not path.strip():
                raise PayloadError(
                    f"task {task.key!r} lists an empty path in files",
                    field=f"tasks[{index}].files[{position}]",
                )
            if _ABSOLUTE_PATH_RE.match(path.strip()):
                raise PayloadError(
                    f"task {task.key!r} lists {path!r} in files, which is absolute; "
                    "files are repo-relative",
                    field=f"tasks[{index}].files[{position}]",
                )
            folded = fold_path(path)
            if folded == ".." or folded.startswith("../"):
                raise PayloadError(
                    f"task {task.key!r} lists {path!r} in files, which climbs out of the "
                    "repository; files are repo-relative",
                    field=f"tasks[{index}].files[{position}]",
                )

    # One checker (`one-checker`): a task, or the delivery, that names its checker beside an older
    # name for a different agent names two, and which one checks is not the reader's to guess.
    for index, task in enumerate(payload.tasks):
        if task.checker and task.reviewer and task.checker != task.reviewer:
            raise PayloadError(
                f"task {task.key!r} names checker {task.checker!r} and reviewer "
                f"{task.reviewer!r}; a task has one checker, so name it as `checker` alone",
                field=f"tasks[{index}].checker",
            )
    if payload.delivery is not None and payload.delivery.checker:
        for name in ("reviewer", "tester"):
            other = getattr(payload.delivery, name)
            if isinstance(other, str) and other and other != payload.delivery.checker:
                raise PayloadError(
                    f"delivery names checker {payload.delivery.checker!r} and {name} {other!r}; "
                    "a build has one default checker, so name it as `checker` alone",
                    field="delivery.checker",
                )

    for collection, label in (
        (payload.acceptance_criteria, "acceptance_criteria"),
        (payload.tasks, "tasks"),
    ):
        duplicate = _duplicate([item.key for item in collection])
        if duplicate is not None:
            raise PayloadError(f"duplicate key {duplicate!r}", field=label)

    # Shape only, per D1: whether a flow can actually be created from these values (an agent
    # that exists, a cron the scheduler can act on unambiguously) is `set_phase`'s question. Here
    # we only refuse what makes the value impossible to interpret at all.
    if payload.delivery is not None and payload.delivery.mode == "flow":
        try:
            from croniter import croniter

            croniter(payload.delivery.cron)
        except ImportError:
            pass
        except Exception as exc:
            raise PayloadError(f"cron does not parse: {exc}", field="delivery.cron") from exc

    if payload.delivery is not None and payload.delivery.stop_at is not None:
        try:
            parsed_stop_at = datetime.fromisoformat(payload.delivery.stop_at)
        except ValueError as exc:
            raise PayloadError(
                "stop_at must be an ISO-8601 timestamp", field="delivery.stop_at"
            ) from exc
        if parsed_stop_at.tzinfo is None:
            raise PayloadError(
                "stop_at must carry a timezone — a naive time leaves it to the Hub to guess which clock is meant",
                field="delivery.stop_at",
            )

    return payload


def payload_to_dict(payload: SpecPayload) -> Dict[str, Any]:
    """The payload as stored — including fields this version does not define.

    `by_alias=True` so `Task.from_` (the reserved word `from` cannot be a Python
    field name) round-trips under the key the payload actually uses, not the
    Python attribute name.

    `delivery` is dropped when `None` (D1, measured): `model_dump` without
    `exclude_none` would otherwise write `"delivery": null` into every payload
    saved from now on, which changes every new save's bytes and turns an
    unchanged `contract`/`gate` resubmission into a spurious metadata proposal
    (`_metadata_bundle`, `spec_service.py`). `exclude_none` globally would also
    drop every stored `reviewer: null` and `from: null`, which are meaningful
    absences elsewhere — only these keys get the treatment.

    `slices` (empty) and `roadmap` (`None`) are dropped for the same reason (C1a): only a roadmap
    and a slice document carry them.
    """
    data = payload.model_dump(mode="json", by_alias=True)
    for key in ("delivery", "roadmap", "already_built", "capabilities", "tag"):
        if data.get(key) is None:
            data.pop(key, None)
    # An unset tester (on by default, tester-amends D4) must not change the bytes of every stored
    # delivery either, nor may a recommendation written without reasons.
    if isinstance(data.get("delivery"), dict):
        for key in ("tester", "builder", "checker"):
            if data["delivery"].get(key) is None:
                data["delivery"].pop(key, None)
        if not data["delivery"].get("reasons"):
            data["delivery"].pop("reasons", None)
        # Nor may the build's settings a recommendation does not name (slice D).
        for key in (
            "driver",
            "level",
            "builders",
            "reviewers",
            "lead",
            "budget_cap_usd",
            "landing",
        ):
            if data["delivery"].get(key) in (None, []):
                data["delivery"].pop(key, None)
    # An open question's slice (F573) is set only on a roadmap's deferred questions: an unset one
    # must not change the bytes of every stored question.
    for question in data.get("open_questions") or []:
        if isinstance(question, dict) and question.get("slice") is None:
            question.pop("slice", None)
    if not data.get("slices"):
        data.pop("slices", None)
    # An undeclared `files` is dropped for the same reason: it must not change the bytes of every
    # task already stored.
    for task in data.get("tasks") or []:
        if not task.get("files"):
            task.pop("files", None)
        # A task naming no builder (slice D) stores as it did before the field existed.
        if task.get("builder") is None:
            task.pop("builder", None)
        if not task.get("builder_is_preference"):
            task.pop("builder_is_preference", None)
        if task.get("checker") is None:
            task.pop("checker", None)
        for reason in ("builder_reason", "checker_reason"):
            if task.get(reason) is None:
                task.pop(reason, None)
        # A task recommending no pool entry (FR-5) stores as it did before the field existed, and
        # an entry giving no effort or reason stores without them.
        for name in ("builder_entry", "checker_entry"):
            if task.get(name) is None:
                task.pop(name, None)
            elif isinstance(task.get(name), dict):
                for part in ("effort", "reason"):
                    if task[name].get(part) is None:
                        task[name].pop(part, None)
    # An uncited requirement stores as before, with no facts key.
    for requirement in data.get("requirements") or []:
        if requirement.get("facts") is None:
            requirement.pop("facts", None)
    # And the criterion check fields: optional (FR-9), so a criterion without them stores as before.
    for criterion in data.get("acceptance_criteria") or []:
        for key in CRITERION_CHECK_FIELDS:
            if criterion.get(key) is None:
                criterion.pop(key, None)
        for stage in criterion.get("stages") or []:
            if isinstance(stage, dict) and stage.get("min_seconds") is None:
                stage.pop("min_seconds", None)
    return data


# ---------------------------------------------------------------------------
# Who builds and checks (`one-checker`, `old-names-still-build`)
# ---------------------------------------------------------------------------


def _named(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def default_builder(payload: Optional[Dict[str, Any]]) -> Optional[str]:
    """The document's default builder: `delivery.builder`, else the flow's `agent`."""
    delivery = (payload or {}).get("delivery")
    if not isinstance(delivery, dict):
        return None
    return _named(delivery.get("builder")) or _named(delivery.get("agent"))


def default_checker(payload: Optional[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """The document's default checker and the field that named it: `checker`, else an older
    document's `tester`, else its `reviewer` (the tester wins: the checker drives the product,
    operator 2026-10-29). `(None, None)` when the document names none."""
    delivery = (payload or {}).get("delivery")
    if not isinstance(delivery, dict):
        return None, None
    for field in ("checker", "tester", "reviewer"):
        name = _named(delivery.get(field))
        if name:
            return name, field
    return None, None


def task_checker(
    payload: Optional[Dict[str, Any]], key: str
) -> Tuple[Optional[str], Optional[str]]:
    """*key*'s checker and who named it: `task` (its own `checker`, or an older document's own
    `reviewer`), else the default checker's field (`checker`, `tester`, `reviewer`). `(None, None)`
    for a key the document does not declare, or a document naming no checker at all."""
    for entry in (payload or {}).get("tasks") or []:
        if not isinstance(entry, dict) or entry.get("key") != key:
            continue
        own = _named(entry.get("checker")) or _named(entry.get("reviewer"))
        if own:
            return own, "task"
        return default_checker(payload)
    return None, None


def preferred_builders(payload: Optional[Dict[str, Any]]) -> Set[str]:
    """The keys of the declared tasks whose `builder` is a preference, not a requirement (F1112)."""
    return {
        str(entry.get("key"))
        for entry in (payload or {}).get("tasks") or []
        if isinstance(entry, dict) and entry.get("key") and entry.get("builder_is_preference")
    }


def declared_people(payload: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Optional[str]]]:
    """Each declared task's own builder and checker by key, as the document names them (an older
    task's `reviewer` read as its checker); a task naming neither is listed with both empty."""
    return {
        str(entry.get("key")): {
            "builder": _named(entry.get("builder")),
            "checker": _named(entry.get("checker")) or _named(entry.get("reviewer")),
        }
        for entry in (payload or {}).get("tasks") or []
        if isinstance(entry, dict) and entry.get("key") and not entry.get("from")
    }


def declared_reasons(payload: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """Each declared task's reasons for its own builder and checker picks, by key; a reason the
    document does not give is left out, and a task giving none is listed with an empty dict."""
    out: Dict[str, Dict[str, str]] = {}
    for entry in (payload or {}).get("tasks") or []:
        if not isinstance(entry, dict) or not entry.get("key") or entry.get("from"):
            continue
        reasons = {}
        for choice in ("builder", "checker"):
            text = entry.get(f"{choice}_reason")
            if isinstance(text, str) and text.strip():
                reasons[choice] = text.strip()
            # The reason for its recommended pool entry (FR-5), as `builder_entry`/`checker_entry`.
            recommended = entry.get(f"{choice}_entry")
            text = recommended.get("reason") if isinstance(recommended, dict) else None
            if isinstance(text, str) and text.strip():
                reasons[f"{choice}_entry"] = text.strip()
        out[str(entry["key"])] = reasons
    return out


def declared_entries(
    payload: Optional[Dict[str, Any]], role: str
) -> Dict[str, Optional[Dict[str, Any]]]:
    """Each declared task's recommended pool entry for *role* (`builder` or `checker`) by key, as
    `{runner_id, effort}`, or None where the task recommends none (FR-5)."""
    out: Dict[str, Optional[Dict[str, Any]]] = {}
    for entry in (payload or {}).get("tasks") or []:
        if not isinstance(entry, dict) or not entry.get("key") or entry.get("from"):
            continue
        recommended = entry.get(f"{role}_entry")
        runner_id = recommended.get("runner_id") if isinstance(recommended, dict) else None
        out[str(entry["key"])] = (
            {"runner_id": runner_id, "effort": recommended.get("effort") or None}
            if isinstance(runner_id, str) and runner_id
            else None
        )
    return out


# ---------------------------------------------------------------------------
# Round trip
# ---------------------------------------------------------------------------

PAYLOAD_ELEMENT_ID = "aw-spec-payload"
PAYLOAD_MIME = "application/agentweave-spec+json"

_PAYLOAD_BLOCK_RE = re.compile(
    r'<script[^>]*id="' + PAYLOAD_ELEMENT_ID + r'"[^>]*>(.*?)</script>',
    re.DOTALL,
)


def embed_payload(data: Dict[str, Any]) -> str:
    """The payload as a script block for the rendered document.

    Carried inside the document rather than in a sidecar file so that the
    document stays self-contained and the two cannot drift apart. The type is
    not a script type any browser executes, and `<` is escaped so no content can
    close the element early.
    """
    encoded = json.dumps(data, indent=2, ensure_ascii=False).replace("<", "\\u003c")
    return f'<script type="{PAYLOAD_MIME}" id="{PAYLOAD_ELEMENT_ID}">\n{encoded}\n</script>'


def has_payload_block(document: str) -> bool:
    """Whether a payload block is present at all, however well or badly it parses.

    `extract_payload` returns None for two different situations — no block, or a
    block that is not readable JSON — and a caller that must tell the operator
    *which* cannot recover that from the None. This answers only the first half,
    so `extract_payload` stays the single interpretation of the block's contents.
    """
    return _PAYLOAD_BLOCK_RE.search(document) is not None


def extract_payload(document: str) -> Optional[Dict[str, Any]]:
    """The payload a rendered document carries, or None if it has none.

    A document without one was not produced by this Hub — hand-written, or
    written by a version that predates the payload block. The caller decides
    what that means; this function does not guess.
    """
    match = _PAYLOAD_BLOCK_RE.search(document)
    if match is None:
        return None
    try:
        parsed = json.loads(match.group(1).replace("\\u003c", "<"))
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None
