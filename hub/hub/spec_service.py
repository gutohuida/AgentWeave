"""Saving a submitted payload: validate, mint, render, write, record.

One function does the whole write because the steps are not independently
useful and half of them leaving a trace would be worse than none. A payload that
fails validation must leave the file exactly as it was — no partial document —
so nothing touches disk until everything that can be refused has been.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from . import (
    readable_ids,
    requirement_coverage,
    requirement_links,
    spec_acknowledgements,
    spec_capability_links,
    spec_completeness,
    spec_criterion_confirmations,
    spec_digest,
    spec_documents,
    spec_identity,
    spec_index,
    spec_journey,
    spec_lifecycle,
    spec_naming,
    spec_tags,
    traces,
)
from . import spec_payload as spec_payload_module
from .db.models import (
    Agent,
    InboundQueueEntry,
    SpecDocument,
    SpecDocumentMerge,
    SpecRequirement,
)
from .project_workspace import ProjectWorkspace
from .spec_manifest import Manifest
from .spec_payload import (
    KEY_RE,
    PayloadError,
    SpecPayload,
    payload_to_dict,
    validate_payload,
)
from .spec_render import SliceOf, SliceState, render_document
from .utils import short_id

logger = logging.getLogger(__name__)


@dataclass
class SaveResult:
    path: str
    phase: str
    identifiers: Dict[str, str] = field(default_factory=dict)
    blocking: List[Dict[str, Any]] = field(default_factory=list)
    divergence: Optional[Dict[str, str]] = None
    warnings: List[Dict[str, Any]] = field(default_factory=list)
    # `ready-means-the-same-thing-to-the-author-and-the-operator`: the one verdict, the notes that
    # never gate, and the gaps the author or the operator chose to leave.
    ready_to_approve: bool = False
    notes: List[Dict[str, Any]] = field(default_factory=list)
    acknowledged: List[Dict[str, Any]] = field(default_factory=list)
    # Set by a fold only: the capability's warnings from before the fold, which `warnings` no
    # longer repeats, so the change is not reported for gaps it did not introduce (F754).
    standing_warnings: List[Dict[str, Any]] = field(default_factory=list)
    # Set by a fold only: True when the capability is not one the change names (FR-7).
    fold_target_not_named: Optional[bool] = None
    # The `content_version` of what this save stored: the copy its author now holds (FR-16).
    version: str = ""
    # `{"from": ..., "to": ...}` when the save itself moved the document's step (`step_by_content`),
    # so its author follows the new step rather than advancing past it (`agent-advances`).
    step_moved: Optional[Dict[str, Optional[str]]] = None


@dataclass
class RenameResult:
    path: str
    previous_path: str


#: The code a write based on a stale copy is refused with (FR-16).
DOCUMENT_CHANGED = "document_changed"


class SaveRefusedError(RuntimeError):  # noqa: N818 - "refused" is the outcome, not a fault
    """The submission cannot be stored, with the reason and where it applies."""

    def __init__(self, message: str, *, code: str, field_path: str = "") -> None:
        self.code = code
        self.field_path = field_path
        super().__init__(message)


async def mint_document_path(
    session: AsyncSession,
    project_id: str,
    workspace: ProjectWorkspace,
    *,
    kind: Optional[str] = None,
    title: Optional[str] = None,
) -> str:
    """A free placeholder path, free against both the records and the disk.

    A name is only available if nothing at all occupies it: a document the
    project has recorded, or a file somebody put there by hand.

    Shared by every route that starts an exploration with no caller-supplied
    path — the operator's `POST /project/documents` and the agent's
    `POST /agent-actions/spec/documents/create` — so there is exactly one
    definition of "taken" to keep consistent.
    """
    recorded = {
        document.path for document in await spec_lifecycle.list_documents(session, project_id)
    }

    def is_taken(candidate: str) -> bool:
        return candidate in recorded or spec_documents.document_exists(workspace, candidate)

    if kind == "capability":
        # Under the corpus's capability root, named from the title (F644).
        return spec_naming.mint_capability_path(title, is_taken)
    return spec_naming.mint_placeholder_path(is_taken)


async def may_write_capability(
    session: AsyncSession, project_id: str, actor: spec_lifecycle.Actor
) -> bool:
    """Whether `actor` may write a capability's content: the operator, or an agent run whose
    `can_admin_specs` switch is on (`an-agent-the-operator-trusts-can-tidy-the-specs`).

    Read from the agent's row on every write, never from the request or the tool list, so turning
    the switch off takes effect on the next call. A run is required: an agent's merge row must name
    the run it came from (`ck_spec_document_merges_actor_is_operator`).
    """
    if actor.kind == "operator":
        return True
    if actor.kind != "agent" or not actor.run_id or not actor.name:
        return False
    switch = await session.scalar(
        select(Agent.can_admin_specs).where(
            Agent.project_id == project_id, Agent.name == actor.name
        )
    )
    return bool(switch)


async def _require_cited_facts_exist(
    session: AsyncSession, workspace: ProjectWorkspace, project_id: str, payload: Any
) -> None:
    """Refuse a requirement citing a fact id no fact in the vault holds, naming the requirement
    and the id. A fact that is archived, superseded or private (its stub only) still holds."""
    cited = [(r.key, f) for r in payload.requirements for f in (r.facts or [])]
    if not cited:
        return
    import asyncio

    from . import vault

    settings = await vault.get_settings(session, project_id)
    known = await asyncio.to_thread(
        vault.fact_ids, workspace.root, Path(settings["effective_private_location"])
    )
    for key, fact in cited:
        if fact not in known:
            raise SaveRefusedError(
                f"requirement {key!r} cites {fact}, which is no fact in the project's vault; "
                "find one with vault_search or vault_read",
                code="fact_unknown",
                field_path=f"requirements.{key}.facts",
            )


async def save_document(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    document: SpecDocument,
    raw_payload: Any,
    *,
    actor: spec_lifecycle.Actor,
    via: str = "write",
    based_on: Optional[str] = None,
) -> Any:
    """Store a submission against an existing document.

    `based_on` is the `content_version` of the copy the submission was made from, when the caller
    knows it (`one-profile-runs-many-turns-at-once-on-different-tasks` FR-16): a document whose
    content is no longer that version was saved by somebody else since, and the save is refused
    (`document_changed`), naming the document and changing nothing. `None` checks nothing here;
    the write itself still never lands over content stored after this function read the file.

    `via` names the path a capability write came by: `"merge"` (`merge_document`) or `"create"`
    (the creation scaffold). A capability's content changes only through a merge, so a direct
    operator write (`"write"`, the default) to one is refused, naming the merge route
    (`a-finished-change-is-folded-into-its-capability`); every other kind is unaffected.

    Incompleteness is reported, not refused: a document under discussion is
    incomplete by definition, and it is approval that cares.
    What *is* refused is a submission against an approved document — silently
    rewriting what an operator approved would make the approval meaningless.

    A capability document is written only by the operator — never by an agent, whatever its run —
    and a document's `kind` is fixed at creation: nothing here may reclassify what a document *is*.
    Both are checked before the approved-document refusal, the same way that refusal is checked
    before anything else, because none of the three depend on the document's phase to make sense.

    The operator reaches this through two paths, and the check below distinguishes neither: a merge
    absorbing an approved change, and a direct write. This docstring used to say "through a merge",
    which was narrower than the check it described — it forbids non-operators, and says nothing
    about mechanism. That wording is why the operator's direct-write route went unbuilt for long
    enough that `spec-document-authority`'s own scenario ("the same submission from the operator
    succeeds") could only be exercised by calling this function in-process.

    Returns a `SaveResult`. Every save applies: the `ProposeResult` an agent's save at
    `contract`/`gate` rigor once returned retired with document rigor
    (`amendments-main-watch-and-the-next-slice`, D3).
    """
    # The kind first, from the raw submission: since validation became kind-aware (C1a D1), a
    # payload of the wrong kind would otherwise be refused for that kind's shape rules, sending the
    # author to fix fields when the document itself is the wrong one.
    raw_kind = raw_payload.get("kind") if isinstance(raw_payload, dict) else None
    if isinstance(raw_kind, str) and raw_kind != document.kind:
        raise SaveRefusedError(
            f"this document is {document.kind!r}; a submission cannot change what a document is",
            code="kind_is_fixed",
        )

    try:
        payload = validate_payload(raw_payload)
    except PayloadError as exc:
        raise SaveRefusedError(str(exc), code="payload_invalid", field_path=exc.field) from exc

    if payload.kind != document.kind:
        raise SaveRefusedError(
            f"this document is {document.kind!r}; a submission cannot change what a document is",
            code="kind_is_fixed",
        )

    if document.kind == "capability" and not await may_write_capability(
        session, document.project_id, actor
    ):
        raise SaveRefusedError(
            "capability documents are written by the operator, or by an agent whose spec-admin "
            "switch the operator turned on",
            code="capability_write_is_the_operators",
        )

    if document.kind == "capability" and via == "write":
        raise SaveRefusedError(
            "a capability document's content changes only through a merge: POST "
            f"/project/documents/{document.path}/merge, naming the finished changes it folds in "
            "(or none, for an edit)",
            code="capability_written_through_merge",
        )

    if document.phase == spec_lifecycle.APPROVED:
        raise SaveRefusedError(
            "this document is approved; reopen it before changing what was approved",
            code="document_approved",
        )

    # A named capability that is not a current capability of this project is refused before
    # anything is written, naming the path (`a-change-names-the-capabilities-it-changes` FR-2).
    if payload.capabilities is not None:
        try:
            await spec_capability_links.require_known(
                session,
                document.project_id,
                spec_capability_links.named({"capabilities": payload.capabilities.model_dump()}),
            )
        except spec_capability_links.LinkRefusedError as exc:
            raise SaveRefusedError(str(exc), code=exc.code, field_path=exc.field) from exc

    await _require_cited_facts_exist(session, workspace, document.project_id, payload)

    # Identity carries forward from whatever is on disk, so a key that already
    # holds an identifier keeps it. A file that has been replaced by hand simply
    # has no identity block, and every key is then new — which is why the
    # divergence below is reported rather than swallowed.
    existing_content = spec_documents.read_document(workspace, document.path)
    stored_before = spec_documents.parse_stored(existing_content)
    if based_on is not None and spec_documents.content_version(existing_content) != based_on:
        raise _changed(document.path)

    # Every save before approval applies, whatever rigor the row still carries: document rigor
    # retired (`amendments-main-watch-and-the-next-slice`, D3), and with it the edit proposals an
    # agent's save at contract/gate became. After approval a change is an amendment.
    return await _apply_and_write(
        session, workspace, document, payload, stored_before, existing_content, actor=actor
    )


async def mint_missing_identity(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    document: SpecDocument,
    *,
    actor: spec_lifecycle.Actor,
) -> List[str]:
    """Identifiers for the requirements a file declares without one, minted by the Hub's write.

    For an adopted file the Hub never wrote (F612): with no `aw_identity` the index skips every
    requirement, so the document asserts nothing on any operator surface. Adoption stays
    read-only (`spec_adoption`); its route calls this afterwards, and it writes only when some
    requirement has no identifier, so a corpus the Hub wrote is never touched. The content is
    the file's own: `_apply_and_write` adds the identity block and the row's hub block.
    Returns the identifiers it minted, in requirement order (empty when it wrote nothing).
    """
    existing_content = spec_documents.read_document(workspace, document.path)
    stored = spec_documents.parse_stored(existing_content)
    if stored is None:
        return []
    try:
        payload = validate_payload(stored)
    except PayloadError:
        return []
    held, _ = spec_identity.read_identity(stored)
    missing = [r.key for r in payload.requirements if r.key not in held]
    if not missing:
        return []
    result = await _apply_and_write(
        session,
        workspace,
        document,
        payload,
        stored,
        existing_content,
        actor=actor,
        extra_detail={"minted_on_adoption": missing},
    )
    return [result.identifiers[key] for key in missing]


async def _apply_and_write(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    document: SpecDocument,
    payload: SpecPayload,
    stored_before: Optional[Dict[str, Any]],
    existing_content: Optional[str],
    *,
    actor: spec_lifecycle.Actor,
    extra_detail: Optional[Dict[str, Any]] = None,
) -> SaveResult:
    """Mint, render, write and record — the write every accepted payload goes through.

    Shared by `save_document` and an accepted or applied amendment (`spec_amendments`), so every
    write gets identity minting, rendering, reindexing and completeness reporting the same way.
    """
    if payload.tag is not None:
        try:
            await spec_tags.claim(session, document, payload.tag)
        except spec_tags.TagTakenError as exc:
            raise SaveRefusedError(str(exc), code="tag_taken", field_path="tag") from exc

    previous_map, high_water = spec_identity.read_identity(stored_before)

    keys = [requirement.key for requirement in payload.requirements]
    identifiers, mark = spec_identity.mint(keys, previous_map, high_water)
    retired = spec_identity.retained(previous_map, keys, spec_identity.read_retired(stored_before))

    # One computation of what a requirement means, shared by the document row and
    # the index. Two would disagree eventually, and the disagreement would show
    # as one surface calling evidence stale while another called it current.
    digests = spec_digest.payload_digests(payload, identifiers)
    carried = spec_identity.carried_digests(
        digests, spec_identity.read_digests(stored_before), retired
    )

    stored = payload_to_dict(payload)
    # Hub-owned, and overwritten unconditionally. An agent that submits an
    # identity block does not get to keep it.
    stored[spec_identity.IDENTITY_FIELD] = spec_identity.identity_block(
        identifiers, mark, retired, carried
    )

    divergence = spec_lifecycle.divergence(document, existing_content)

    # The step moves before the file is written, so the stored hub block carries the step the row
    # does; written after, a save would leave the file one step behind its row until the next one.
    reached = spec_journey.step_by_content(payload, document, spec_journey.load(workspace))
    move = {"from": document.step, "to": reached}
    if reached is not None:
        document.step = reached
    if spec_journey.has_journey(document):
        spec_journey.stage_pre_mortem(session, document, spec_journey.load(workspace))

    # Stored as the payload plus the row's hub block (FR-1); the page is rendered when it is read.
    # Refused if the file changed after `existing_content` was read (FR-16): every caller awaits
    # between its read and this write, and another write landing there must not be replaced.
    try:
        content = spec_documents.write_payload(
            workspace,
            document.path,
            stored,
            hub_block(document, existing_content),
            expected_version=spec_documents.content_version(existing_content),
        )
    except spec_documents.DocumentChangedError as exc:
        raise _changed(exc.path) from exc

    await spec_lifecycle.record_content(
        session,
        document,
        actor=actor,
        content=content,
        digests=digests,
        title=payload.title,
        extra_detail=extra_detail,
    )

    # Reindexed in the same transaction that recorded the write. An index that
    # could be a save behind would answer "what serves this requirement?" about a
    # document that no longer exists in that form.
    await spec_index.reindex_document(
        session,
        document,
        spec_index.requirements_from_payload(stored) or [],
        actor=actor,
        source=spec_index.SOURCE_HUB,
    )

    # F1123: the unclaimed-slice advice is for the author naming a slice, so it rides the save
    # result only; Approve, Propose and Check no longer show it to the operator.
    # A save that fills in what later steps produce moves the step to where the content stands, so
    # `steps_skipped` is left to missing and custom steps (ready-means-the-same-thing FR-13).
    if reached is not None:
        await spec_lifecycle.record_event(
            session,
            document,
            kind="journey",
            actor=actor,
            detail={"step": move, "by": "save"},
        )
    report = await readiness(session, workspace, document, payload, for_save=True, prune=True)
    return SaveResult(
        path=document.path,
        phase=document.phase,
        identifiers=identifiers,
        blocking=report.refusals,
        divergence=({"recorded": divergence[0], "found": divergence[1]} if divergence else None),
        warnings=report.warnings,
        ready_to_approve=report.ready,
        notes=report.notes,
        acknowledged=report.acknowledged,
        version=spec_documents.content_version(content),
        step_moved=move if reached is not None else None,
    )


def _changed(path: str) -> SaveRefusedError:
    """The refusal of a write based on a copy older than the document (FR-16)."""
    return SaveRefusedError(
        f"{path} changed since it was read: somebody else saved it after the copy this change "
        "was based on, and nothing was written. Read it again (read_spec_document) and make the "
        "change to what it holds now",
        code=DOCUMENT_CHANGED,
    )


async def served_keys(session: AsyncSession, document: SpecDocument, payload: SpecPayload) -> set:
    """Keys of `payload`'s requirements something already serves, for `requirement_without_task`.

    A hand-made board task (`requirement_links.served_keys`), or accepted evidence at the wording
    `payload` gives the requirement (F752): work built with tests and recorded as a change after
    the fact has no task, and its demonstrated requirements are not "implemented by nothing".
    Coverage decides what is demonstrated (`verified`, so partial-only evidence is not); the digest
    comparison keeps evidence for an earlier wording from serving a payload that rewords it.
    """
    served = await requirement_links.served_keys(session, document.id)
    report = await requirement_coverage.document_coverage(session, document.project_id, document.id)
    verified = {
        entry.requirement_id
        for entry in report.requirements
        if entry.state == requirement_coverage.VERIFIED
    }
    if not verified:
        return served
    rows = (
        (await session.execute(select(SpecRequirement).where(SpecRequirement.id.in_(verified))))
        .scalars()
        .all()
    )
    criteria: Dict[str, list] = {}
    for criterion in payload.acceptance_criteria:
        criteria.setdefault(criterion.requirement, []).append(criterion)
    by_key = {requirement.key: requirement for requirement in payload.requirements}
    for row in rows:
        requirement = by_key.get(row.key)
        if requirement is not None and row.digest == spec_digest.semantic_digest(
            requirement, criteria.get(row.key, [])
        ):
            served.add(row.key)
    return served


@dataclass(frozen=True)
class Readiness:
    """What a document reports at one moment, the one list the save result, Check and Approve share
    (`ready-means-the-same-thing-to-the-author-and-the-operator` FR-1, FR-2).

    `refusals` nothing passes; `gaps` are open, the operator may approve over them; `notes` gate
    nothing (`NOTE_CODES`); `acknowledged` are gaps somebody chose to leave, with their reason.
    """

    refusals: List[Dict[str, Any]]
    gaps: List[Dict[str, Any]]
    notes: List[Dict[str, Any]]
    acknowledged: List[Dict[str, Any]]
    # Each criterion marked a guard, with its requirement's identifier: what approval shows the
    # operator the drive will not need to fail (`existing-behaviour-is-caught-before-the-build` D6).
    guards: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        """True exactly when Approve would not stop: no refusal and no unacknowledged gap."""
        return not self.refusals and not self.gaps

    @property
    def warnings(self) -> List[Dict[str, Any]]:
        """The open gaps and the notes, as a save's and a Check's `warnings` have always held them."""
        return [*self.gaps, *self.notes]


async def readiness(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    document: SpecDocument,
    payload: SpecPayload,
    *,
    for_save: bool = False,
    prune: bool = False,
) -> Readiness:
    """The single computation of a document's refusals, gaps, notes and acknowledged gaps.

    `for_save` adds the unclaimed-slice advice that only the author's save carries (F1123).
    `prune` drops the acknowledgements whose gap is no longer reported (FR-4); only a write
    passes it, so a Check stays read-only.
    """
    board_served = await served_keys(session, document, payload)
    approved_paths = await spec_lifecycle.approved_document_paths(session, document.project_id)
    roadmaps = await roadmap_states(session, workspace, document.project_id, payload)
    proposed = (
        await spec_capability_links.proposed_titles(session, workspace, document.project_id)
        if payload.kind == "change-spec" and not payload.tasks and payload.capabilities
        else frozenset()
    )
    change = payload.kind == "change-spec"
    confirmations = (
        await spec_criterion_confirmations.digests(session, document)
        if change and payload.acceptance_criteria
        else {}
    )
    findings = [
        *spec_completeness.check(
            payload,
            board_served=board_served,
            approved_document_paths=approved_paths,
            roadmaps=roadmaps,
            proposed_capabilities=proposed,
            confirmations=confirmations,
        ),
        *spec_completeness.approval_gaps(payload),
        # Same-file tasks with no order between them run in parallel and collide (F694).
        *spec_completeness.overlap_warnings(payload),
        # F1014: tasks that declare no files hide any overlap.
        *spec_completeness.undeclared_files_warnings(payload),
        *spec_completeness.test_only_task_warnings(payload),
        *spec_completeness.reviewer_undeclared_warnings(payload),
        *spec_completeness.recommended_people_warnings(payload),
        *capability_link_notes(payload),
        *await _pool_entry_warnings(session, document.project_id, payload),
        *_steps_skipped(workspace, document),
        *await _amendments_unreviewed(session, document),
        *await _vault_warnings(session, workspace, document),
        *(await _pre_mortem_gap(session, document) if change else []),
    ]
    if for_save:
        findings.extend(await _unclaimed_slices(session, workspace, document.project_id, payload))
    seen: set = set()
    unique = []
    for finding in findings:
        identity = (finding.code, finding.where, finding.message)
        if identity not in seen:
            seen.add(identity)
            unique.append(finding)
    refusals, rest = spec_completeness.split(unique)
    notes = [f.to_dict() for f in rest if f.code in NOTE_CODES]
    gaps = [f for f in rest if f.code not in NOTE_CODES]

    rows = await spec_acknowledgements.rows_for(session, document)
    if prune:
        await spec_acknowledgements.prune(
            session, document, rows, [(f.code, f.where) for f in gaps]
        )
    open_gaps: List[Dict[str, Any]] = []
    acknowledged: List[Dict[str, Any]] = []
    for gap in gaps:
        row = rows.get((gap.code, gap.where))
        if row is None:
            open_gaps.append(gap.to_dict())
        else:
            acknowledged.append(spec_acknowledgements.entry(gap.to_dict(), row))
    guards = await spec_criterion_confirmations.guards(session, document, payload) if change else []
    return Readiness([f.to_dict() for f in refusals], open_gaps, notes, acknowledged, guards)


async def merge_document(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    capability_document: SpecDocument,
    source_documents: List[SpecDocument],
    raw_payload: Any,
    *,
    actor: spec_lifecycle.Actor,
    note: str = "",
    detail: Optional[Dict[str, Any]] = None,
    based_on: Optional[str] = None,
) -> SaveResult:
    """Fold a finished change's content into a capability document, by explicit authored merge.

    `based_on` is `save_document`'s: the version of the capability `raw_payload` was built from.

    Resolving the path arguments to documents and refusing an unfinished or mistargeted merge
    (design D5 steps 1-4) is the API handler's job, matching this file's existing split between
    "the API resolves what a path names" and "the service acts once it has documents in hand." This
    function does the write: the content lands through `save_document`, the same function every
    other content write uses, so every one of its refusals (malformed payload, kind mismatch) and
    every one of its side effects (identity minting, rendering, reindexing) apply here exactly as
    they would to any other caller — not a second, looser implementation of the same thing. One
    `SpecDocumentMerge` row per named source records that this specific fold happened and who did
    it; one `"merged"` event on the capability document is the single copy of that fact in the
    per-document history a reader already knows to check (no matching event on the source's side —
    `spec_document_merges` already answers "what did this change's merge do" by querying
    `change_document_id`).

    Committing and broadcasting `spec_updated` is the caller's job too, the same way it is for
    every other route in `spec.py` — this function only prepares the session.
    """
    result = await save_document(
        session,
        workspace,
        capability_document,
        raw_payload,
        actor=actor,
        via="merge",
        based_on=based_on,
    )
    if not source_documents:
        # A merge naming no change is the operator editing the capability: recorded as one, so
        # every change to a capability's content has a history entry saying where it came from.
        await spec_lifecycle.record_event(
            session,
            capability_document,
            kind="merged",
            actor=actor,
            detail={"change_document_id": None, "edit": True, "note": note},
        )
    for source in source_documents:
        session.add(
            SpecDocumentMerge(
                id=f"spmrg-{short_id()}",
                project_id=capability_document.project_id,
                capability_document_id=capability_document.id,
                change_document_id=source.id,
                actor_kind=actor.kind,
                actor=actor.name or "",
                run_id=actor.run_id,
                note=note,
            )
        )
        await spec_lifecycle.record_event(
            session,
            capability_document,
            kind="merged",
            actor=actor,
            detail={"change_document_id": source.id, "note": note, **(detail or {})},
        )
    return result


class FoldRefusedError(Exception):
    """A fold the Hub will not perform; raised before anything is written."""

    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


@dataclass
class FoldItem:
    """One change requirement to fold, and what the operator changed about it on the way in."""

    key: str
    as_key: Optional[str] = None
    statement: Optional[str] = None
    modal: Optional[str] = None
    replaces: Optional[str] = None


@dataclass
class FoldAlgorithm:
    """One change algorithm to fold, by name, optionally in place of a named capability one."""

    name: str
    replaces: Optional[str] = None


@dataclass
class FoldCriterion:
    """A change criterion folded in place of a named capability criterion, under its key (F753)."""

    key: str
    replaces: str


@dataclass
class FoldDraft:
    payload: Dict[str, Any]
    #: One entry per folded requirement: `from` (the change's key), `key` (the capability's), the
    #: text it lands with, and `replaces` when it overwrites an existing capability requirement.
    requirements: List[Dict[str, Any]]
    collisions: List[str]
    #: What the capability holds before the fold, in its order, for choosing what to retire:
    #: `{key, statement}` per requirement, `{key, requirement, then}` per criterion.
    capability_requirements: List[Dict[str, Any]] = field(default_factory=list)
    capability_criteria: List[Dict[str, Any]] = field(default_factory=list)
    #: `{name, steps}` per capability algorithm, and `{from, name, replaces}` per folded one.
    capability_algorithms: List[Dict[str, Any]] = field(default_factory=list)
    algorithms: List[Dict[str, Any]] = field(default_factory=list)
    #: Gaps the draft itself introduces (F757): `{code, where, message}`, shaped like a save's.
    warnings: List[Dict[str, Any]] = field(default_factory=list)


def _strings(value: Any) -> Iterator[Tuple[str, str]]:
    """Every string under `value`, with the field it sits in (`steps[1]`, `rationale`)."""
    if isinstance(value, str):
        yield "", value
    elif isinstance(value, dict):
        for name, inner in value.items():
            if name in ("key", "requirement", "name", "modal", "requirements"):
                continue
            for where, text in _strings(inner):
                yield name + where, text
    elif isinstance(value, list):
        for index, inner in enumerate(value):
            for where, text in _strings(inner):
                yield f"[{index}]" + where, text


def _names_key(text: str, key: str) -> bool:
    """Whether `text` names `key` as a key and not as a word.

    A hyphenated key is a key wherever it stands alone; a one-word key only when marked up
    (`*key*`, `` `key` ``, quotes), since `glow` in a sentence is just the word.
    """
    edge = r"(?<![A-Za-z0-9-])" + re.escape(key) + r"(?![A-Za-z0-9-])"
    if "-" in key:
        return re.search(edge, text) is not None
    return re.search(r"[*`'\"_]" + re.escape(key) + r"[*`'\"_]", text) is not None


def _renamed_key_warnings(
    renamed: Dict[str, str], texts: Iterable[Tuple[str, str, str]]
) -> List[Dict[str, Any]]:
    """A warning for each folded `(what, where, text)` that names a key the fold renames (F757)."""
    found = []
    for what, where, text in texts:
        for old, new in renamed.items():
            if old != new and _names_key(text, old):
                found.append(
                    {
                        "code": "fold_renamed_key_named",
                        "where": f"{what}.{where}" if where else what,
                        "message": (
                            f"{what} names {old!r}, which this fold files as {new!r}; in the "
                            f"capability the name points at nothing. Keep the key (as_key) or "
                            f"reword the text"
                        ),
                    }
                )
    return found


def fold_key(change_path: str, key: str) -> str:
    """`<change-slug>-<key>`, the slug trimmed from the right so the whole is a valid payload key."""
    slug = change_path.rstrip("/").split("/")[-2]
    room = 64 - len(key) - 1
    if room < 1:
        return key
    return f"{slug[:room].rstrip('-')}-{key}"


def _read(workspace: ProjectWorkspace, document: SpecDocument) -> Dict[str, Any]:
    payload = spec_documents.read_payload(workspace, document.path)
    if payload is None:
        raise FoldRefusedError(f"{document.path} has no readable content", code="fold_unreadable")
    return payload


def _require_approved_change(
    change: SpecDocument, capability_path: str = "", folded_into: Sequence[str] = ()
) -> None:
    """The draft and the fold both refuse a change that is not an approved change-spec (F547).

    One exception (F753): a change archived after a fold is still folded into a capability no merge
    has folded it into, since the default archives on the first fold of a change touching two.
    """
    if change.kind == "change-spec" and change.phase == spec_lifecycle.ARCHIVED and folded_into:
        if capability_path in folded_into:
            raise FoldRefusedError(
                f"{change.path} is already folded into {capability_path}",
                code="fold_already_folded",
            )
        return
    if change.kind != "change-spec" or change.phase != spec_lifecycle.APPROVED:
        raise FoldRefusedError(
            f"{change.path} is {change.phase!r}; only an approved change, or an archived one "
            "already folded into another capability, is folded",
            code="fold_change_not_approved",
        )


def fold_draft(
    workspace: ProjectWorkspace,
    change: SpecDocument,
    capability: SpecDocument,
    items: Optional[List[FoldItem]] = None,
    retire: Sequence[str] = (),
    retire_criteria: Sequence[str] = (),
    *,
    algorithms: Optional[Sequence[FoldAlgorithm]] = None,
    retire_algorithms: Sequence[str] = (),
    criteria: Sequence[FoldCriterion] = (),
    folded_into: Sequence[str] = (),
) -> FoldDraft:
    """The capability's payload with the change's requirements appended, and what collides.

    Pure: reads both files and writes nothing. `items` chooses and edits what is folded; `None`
    folds every requirement verbatim under `fold_key`. A draft key the capability already holds is
    a collision, reported and left out of the payload, unless the item names it in `replaces`.
    Criteria follow their requirement, re-pointed at its new key.

    `retire` removes capability requirements the change supersedes, their criteria with them, and
    `retire_criteria` removes single criteria (F533): amending a criterion is retiring the old one
    and folding the new. Both name what the capability holds today, and a requirement cannot be
    replaced and retired in one fold.

    Algorithms fold the same way (F753): `None` folds every change algorithm, a name the capability
    holds collides unless named in `replaces`, and `retire_algorithms` removes capability ones.
    `criteria` puts a change criterion in place of a named capability criterion, under its key.
    `folded_into` is where merges have already folded the change (`_require_approved_change`).
    """
    _require_approved_change(change, capability.path, folded_into)
    if capability.kind != "capability":
        raise FoldRefusedError(
            f"{capability.path} is not a capability document", code="fold_target_not_capability"
        )
    if capability.phase != spec_lifecycle.CURRENT:
        raise FoldRefusedError(
            f"{capability.path} is retired; nothing is folded into a retired capability",
            code="capability_retired",
        )
    source = _read(workspace, change)
    target = _read(workspace, capability)
    by_key = {r["key"]: r for r in source.get("requirements") or []}
    if items is None:
        items = [FoldItem(key=key) for key in by_key]
    existing = {r["key"] for r in target.get("requirements") or []}
    existing_criteria = {c["key"] for c in target.get("acceptance_criteria") or []}

    requirements = [dict(r) for r in target.get("requirements") or []]
    capability_criteria = [dict(c) for c in target.get("acceptance_criteria") or []]
    folded: List[Dict[str, Any]] = []
    collisions: List[str] = []
    renamed: Dict[str, str] = {}
    for item in items:
        original = by_key.get(item.key)
        if original is None:
            raise FoldRefusedError(
                f"{change.path} has no requirement {item.key!r}", code="fold_unknown_requirement"
            )
        if item.replaces is not None and item.replaces not in existing:
            raise FoldRefusedError(
                f"{capability.path} has no requirement {item.replaces!r} to replace",
                code="fold_replaces_unknown",
            )
        key = item.replaces or item.as_key or fold_key(change.path, item.key)
        if not KEY_RE.match(key):
            raise FoldRefusedError(
                f"{key!r} is not a valid requirement key (lowercase letters, digits and hyphens, "
                "at most 64)",
                code="fold_key_invalid",
            )
        entry = {**original, "key": key}
        if item.statement is not None:
            entry["statement"] = item.statement
        if item.modal is not None:
            entry["modal"] = item.modal
        folded.append(
            {
                "from": item.key,
                "key": key,
                "statement": entry["statement"],
                "modal": entry.get("modal"),
                "replaces": item.replaces,
            }
        )
        if item.replaces is not None:
            requirements = [entry if r["key"] == key else r for r in requirements]
        elif key in existing or key in renamed.values():
            collisions.append(key)
            continue
        else:
            requirements.append(entry)
        renamed[item.key] = key

    source_criteria = {c["key"]: c for c in source.get("acceptance_criteria") or []}
    replacing: Dict[str, str] = {}
    for criterion_item in criteria:
        if criterion_item.key not in source_criteria:
            raise FoldRefusedError(
                f"{change.path} has no criterion {criterion_item.key!r}",
                code="fold_unknown_criterion",
            )
        if criterion_item.replaces not in existing_criteria:
            raise FoldRefusedError(
                f"{capability.path} has no criterion {criterion_item.replaces!r} to replace",
                code="fold_replaces_unknown",
            )
        if criterion_item.replaces in replacing.values():
            collisions.append(criterion_item.replaces)
        replacing[criterion_item.key] = criterion_item.replaces

    for criterion in source.get("acceptance_criteria") or []:
        new_requirement = renamed.get(criterion.get("requirement"))
        replaced_key = replacing.get(criterion["key"])
        if replaced_key is not None:
            # Under the capability's key, on the requirement its own was folded as, else on the
            # one the replaced criterion demonstrated.
            capability_criteria = [
                (
                    {
                        **criterion,
                        "key": replaced_key,
                        "requirement": new_requirement or c.get("requirement"),
                    }
                    if c["key"] == replaced_key
                    else c
                )
                for c in capability_criteria
            ]
            continue
        if new_requirement is None:
            continue
        key = fold_key(change.path, criterion["key"])
        if key in existing_criteria:
            collisions.append(key)
            continue
        capability_criteria.append({**criterion, "key": key, "requirement": new_requirement})

    source_algorithms = {a["name"]: a for a in source.get("algorithms") or []}
    existing_algorithms = [a["name"] for a in target.get("algorithms") or []]
    if algorithms is None:
        algorithms = [FoldAlgorithm(name=name) for name in source_algorithms]
    algorithm_list = [dict(a) for a in target.get("algorithms") or []]
    folded_algorithms: List[Dict[str, Any]] = []
    for algorithm in algorithms:
        original_algorithm = source_algorithms.get(algorithm.name)
        if original_algorithm is None:
            raise FoldRefusedError(
                f"{change.path} has no algorithm {algorithm.name!r}",
                code="fold_unknown_algorithm",
            )
        if algorithm.replaces is not None and algorithm.replaces not in existing_algorithms:
            raise FoldRefusedError(
                f"{capability.path} has no algorithm {algorithm.replaces!r} to replace",
                code="fold_replaces_unknown",
            )
        folded_algorithms.append({"name": algorithm.name, "replaces": algorithm.replaces})
        if algorithm.replaces is not None:
            algorithm_list = [
                dict(original_algorithm) if a["name"] == algorithm.replaces else a
                for a in algorithm_list
            ]
        elif algorithm.name in existing_algorithms:
            collisions.append(algorithm.name)
        else:
            algorithm_list.append(dict(original_algorithm))

    unknown = (
        [key for key in retire if key not in existing]
        + [key for key in retire_criteria if key not in existing_criteria]
        + [name for name in retire_algorithms if name not in existing_algorithms]
    )
    if unknown:
        raise FoldRefusedError(
            f"{capability.path} has nothing to retire under " + ", ".join(unknown),
            code="fold_retire_unknown",
        )
    replaced = {item.replaces for item in items if item.replaces is not None}
    replaced_algorithms = {a.replaces for a in algorithms if a.replaces is not None}
    both = (
        [key for key in retire if key in replaced]
        + [key for key in retire_criteria if key in replacing.values()]
        + [name for name in retire_algorithms if name in replaced_algorithms]
    )
    if both:
        raise FoldRefusedError(
            ", ".join(both) + " is both replaced and retired by this fold; choose one",
            code="fold_retire_replaced",
        )
    retired = set(retire)
    requirements = [r for r in requirements if r["key"] not in retired]
    capability_criteria = [
        c
        for c in capability_criteria
        if c["key"] not in set(retire_criteria) and c.get("requirement") not in retired
    ]
    algorithm_list = [a for a in algorithm_list if a["name"] not in set(retire_algorithms)]
    # A replacement under another name can meet a capability algorithm of that name.
    names = [a["name"] for a in algorithm_list]
    collisions.extend(dict.fromkeys(n for n in names if names.count(n) > 1 and n not in collisions))

    carried = [
        (f"requirement {key!r}", where, text)
        for key, entry in ((e["key"], e) for e in requirements if e["key"] in renamed.values())
        for where, text in _strings(entry)
    ]
    carried += [
        (f"algorithm {a['name']!r}", where, text)
        for a in algorithm_list
        if a["name"] in {f["name"] for f in folded_algorithms}
        for where, text in _strings(a)
    ]
    carried += [
        (f"criterion {c['key']!r}", where, text)
        for c in capability_criteria
        if c.get("requirement") in renamed.values() and c["key"] not in existing_criteria
        for where, text in _strings(c)
    ]
    warnings = _renamed_key_warnings(renamed, carried)

    payload = {**target, "requirements": requirements, "acceptance_criteria": capability_criteria}
    if algorithm_list or "algorithms" in target:
        payload["algorithms"] = algorithm_list
    return FoldDraft(
        payload=payload,
        requirements=folded,
        collisions=collisions,
        capability_requirements=[
            {"key": r["key"], "statement": r.get("statement", "")}
            for r in target.get("requirements") or []
        ],
        capability_criteria=[
            {"key": c["key"], "requirement": c.get("requirement"), "then": c.get("then", "")}
            for c in target.get("acceptance_criteria") or []
        ],
        capability_algorithms=[
            {"name": a["name"], "steps": list(a.get("steps") or [])}
            for a in target.get("algorithms") or []
        ],
        algorithms=folded_algorithms,
        warnings=warnings,
    )


async def fold(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    change: SpecDocument,
    capability: SpecDocument,
    items: Optional[List[FoldItem]],
    **options: Any,
) -> Tuple[SaveResult, bool]:
    """`_fold`, as a trace of its own (`background-work-is-a-trace`)."""
    attributes = {"aw.spec.change": change.path, "aw.spec.capability": capability.path}
    async with traces.work("spec_fold", change.project_id, **attributes):
        return await _fold(session, workspace, change, capability, items, **options)


async def _fold(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    change: SpecDocument,
    capability: SpecDocument,
    items: Optional[List[FoldItem]],
    *,
    actor: spec_lifecycle.Actor,
    archive: bool = True,
    note: str = "",
    retire: Sequence[str] = (),
    retire_criteria: Sequence[str] = (),
    algorithms: Optional[Sequence[FoldAlgorithm]] = None,
    retire_algorithms: Sequence[str] = (),
    criteria: Sequence[FoldCriterion] = (),
) -> Tuple[SaveResult, bool]:
    """Fold a finished change into a capability through the merge, then archive the change.

    Every refusal is decided before the merge writes anything. Returns the merge's result and
    whether the change was archived: where the merge only proposes (a non-operator actor at
    `contract`/`gate` rigor; the operator's writes since fix-D8), nothing was folded yet, and the
    change stays approved for the archive guard to keep honest. A change already archived after a
    fold into another capability is folded and stays archived (F753).
    """
    folded_into = await spec_lifecycle.merged_into(session, change)
    _require_approved_change(change, capability.path, folded_into)
    open_tasks = await spec_lifecycle.open_task_ids(session, change)
    if open_tasks:
        raise FoldRefusedError(
            "this change still has open tasks (" + ", ".join(open_tasks) + "); a change is "
            "folded once its work is decided",
            code="fold_tasks_open",
        )
    # The capability as the draft reads it, so a save landing before the merge writes is not
    # replaced by a payload built from the copy before it (FR-16).
    based_on = spec_documents.content_version(
        spec_documents.read_document(workspace, capability.path)
    )
    draft = fold_draft(
        workspace,
        change,
        capability,
        items,
        retire,
        retire_criteria,
        algorithms=algorithms,
        retire_algorithms=retire_algorithms,
        criteria=criteria,
        folded_into=folded_into,
    )
    if draft.collisions:
        raise FoldRefusedError(
            f"{capability.path} already has " + ", ".join(draft.collisions) + "; rename what is "
            "folded, or name what it replaces",
            code="fold_key_collision",
        )
    standing = await _standing_warnings(session, workspace, capability)
    # FR-7: a fold into a capability the change does not name is allowed, and its record says so.
    off_link = not spec_capability_links.target_is_named(
        spec_capability_links.named(_read(workspace, change)), capability
    )
    result = await merge_document(
        session,
        workspace,
        capability,
        [change],
        draft.payload,
        actor=actor,
        note=note,
        detail={spec_capability_links.FOLD_TARGET_NOT_NAMED: off_link},
        based_on=based_on,
    )
    if isinstance(result, SaveResult):
        result.fold_target_not_named = off_link
        result.standing_warnings = [w for w in result.warnings if _identity(w) in standing]
        result.warnings = [w for w in result.warnings if _identity(w) not in standing]
        result.warnings.extend(draft.warnings)
    if not archive or change.phase == spec_lifecycle.ARCHIVED:
        return result, False
    await spec_lifecycle.transition(
        session,
        change,
        to_phase=spec_lifecycle.ARCHIVED,
        actor=actor,
        workspace=workspace,
        reason=f"folded into {capability.path}",
    )
    # The file's status line is a copy for its reader; the phase route refreshes it after every
    # transition, and a fold that archives must too.
    await rerender_phase(session, workspace, change)
    return result, True


def _identity(warning: Dict[str, Any]) -> Tuple[str, str]:
    # Not `where`: it is an index, and a retired requirement shifts the ones after it.
    return warning["code"], warning["message"]


async def _standing_warnings(
    session: AsyncSession, workspace: ProjectWorkspace, capability: SpecDocument
) -> set:
    """The warnings a write of the capability's stored payload reports, before a fold."""
    try:
        payload = validate_payload(_read(workspace, capability))
    except PayloadError:
        return set()
    report = await readiness(session, workspace, capability, payload)
    return {_identity(w) for w in (*report.warnings, *report.acknowledged)}


async def rename_document(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    document: SpecDocument,
    subject: str,
    *,
    actor: spec_lifecycle.Actor,
) -> RenameResult:
    """Give a document the name its subject earned.

    The caller supplies prose and the Hub derives the path. It is not an
    oversight that there is no way to pass a path: `validate_spec_path` is the
    single control keeping a document from being written to an arbitrary
    location beneath `spec/`, and a rename that accepted a destination would
    expose that control to the least trusted caller in the system as its only
    guard. Deriving a slug makes a traversal, a hidden segment or a different
    filename unexpressible rather than merely rejected.

    Everything that can be refused is refused before anything moves. The
    filesystem move goes last because a transaction rolls back and a file move
    does not.
    """
    if document.first_approved_at is not None:
        # Not `phase == APPROVED`: approval has two exits, archive and reopen, and both unfreeze
        # the path if this checked current phase alone — which the refusal's own reason ("its path
        # is part of what was approved") does not intend. `first_approved_at` is set once and never
        # reset (`spec_lifecycle.transition`), so this is monotone: once ever-approved, always
        # refused, even after archiving or reopening (design D6).
        raise SaveRefusedError(
            "this document is approved; its path is part of what was approved",
            code="document_approved",
        )

    new_path = spec_naming.document_path_for(subject)
    if new_path is None:
        raise SaveRefusedError(
            "that subject yields no usable name; say in words what the document is about",
            code="subject_unusable",
            field_path="subject",
        )

    previous_path = document.path
    if new_path == previous_path:
        return RenameResult(path=previous_path, previous_path=previous_path)

    occupant = await spec_lifecycle.get_document(session, document.project_id, new_path)
    if occupant is not None:
        raise SaveRefusedError(
            f"another document already occupies {new_path}",
            code="document_exists",
        )
    if spec_documents.document_exists(workspace, new_path):
        raise SaveRefusedError(
            f"a file already exists at {new_path}",
            code="path_occupied",
        )

    document.path = new_path
    # The subject is why the rename happened, so it is the document's title from here. Leaving the
    # placeholder in place meant every surface that lists documents showed a name contradicting the
    # document's own location until some later save happened to correct it.
    document.title = subject.strip() or document.title
    await readable_ids.follow_title(session, document)
    await _repoint_pending_input(session, document.project_id, previous_path, new_path)
    spec_documents.move_document(workspace, previous_path, new_path)
    # F742: the file's own title follows the row's. The index is built from the row and the
    # manifest compares it with the file, so a stale file title read as a metadata conflict.
    # After the move, like the index: a failed write leaves what a rewrite repairs, never a
    # refused rename of a file that already moved.
    try:
        content = spec_documents.read_document(workspace, new_path)
        stored = spec_documents.parse_stored(content)
        if stored is not None and stored.get("title") != document.title:
            stored["title"] = document.title
            spec_documents.write_payload(
                workspace, new_path, stored, spec_documents.parse_hub(content)
            )
    except OSError:
        logger.warning("the title of %s could not follow its rename", new_path, exc_info=True)
    # F730: the index follows the move. Without it the renamed document read as missing at its old
    # path and unfiled (no title, no Place under) at its new one until somebody rebuilt the index.
    # After the move, like it, because a file move does not roll back; a failed index write leaves
    # what a rebuild repairs, never a refused rename of a file that already moved.
    try:
        spec_documents.repoint_index(
            workspace,
            lambda path: new_path if path == previous_path else path,
            titles={new_path: document.title},
        )
    except OSError:
        logger.warning("the index could not follow the rename of %s", previous_path, exc_info=True)
    await spec_lifecycle.record_event(
        session,
        document,
        kind="renamed",
        actor=actor,
        detail={"from": previous_path, "to": new_path, "subject": subject},
    )
    return RenameResult(path=new_path, previous_path=previous_path)


async def _repoint_pending_input(
    session: AsyncSession, project_id: str, previous_path: str, new_path: str
) -> None:
    """Point queued turns at the document's new path.

    A queue entry carries the path that was open when it was queued, because a
    busy agent's turn starts from a later scheduler call than the one that
    queued it. A rename in between would otherwise hand the agent a path that no
    longer resolves.

    Only undelivered entries. A delivered entry records what was open when its
    turn ran, and rewriting history to keep it tidy is how a record stops being
    one.
    """
    await session.execute(
        update(InboundQueueEntry)
        .where(
            InboundQueueEntry.project_id == project_id,
            InboundQueueEntry.spec_document == previous_path,
            InboundQueueEntry.delivered_at.is_(None),
        )
        .values(spec_document=new_path)
    )


def roadmap_slices(workspace: ProjectWorkspace, path: str) -> List[Dict[str, Any]]:
    """A roadmap's stored slices, in order, or [] when its file has none to read."""
    from . import spec_reading

    try:
        stored = spec_reading.read_payload_once(workspace, path)
    except Exception:  # noqa: BLE001 -- an unreadable roadmap holds no slice, which is the finding
        return []
    slices = (stored or {}).get("slices") or []
    return [item for item in slices if isinstance(item, dict) and item.get("key")]


def slice_of(workspace: ProjectWorkspace, payload: SpecPayload) -> Optional[SliceOf]:
    """The line a slice document renders under its title, from the roadmap's own file (C1a D7).

    From the file and not the database, so every render path (save, phase, corpus) can supply it
    and all of them agree. A roadmap that cannot be read still names the key and the path.
    """
    if payload.roadmap is None:
        return None
    path, key = payload.roadmap.document, payload.roadmap.slice
    try:
        content = spec_documents.read_document(workspace, path)
    except Exception:  # noqa: BLE001 -- the line degrades to the key and the path
        content = None
    stored = spec_documents.parse_stored(content) or {}
    named = next(
        (
            item
            for item in stored.get("slices") or []
            if isinstance(item, dict) and item.get("key") == key
        ),
        {},
    )
    return SliceOf(
        key=key,
        title=str(named.get("title") or ""),
        roadmap_path=path,
        roadmap_title=str(stored.get("title") or path),
    )


async def roadmap_states(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    project_id: str,
    payload: SpecPayload,
) -> Dict[str, spec_completeness.RoadmapState]:
    """The state of the roadmap a slice document names, for `spec_completeness.check` (C1a D3).

    Empty when the payload names none, or names a path that is not a roadmap of this project — the
    check then reports it as missing.
    """
    if payload.roadmap is None:
        return {}
    row = await spec_lifecycle.get_document(session, project_id, payload.roadmap.document)
    if row is None or row.kind != "roadmap":
        return {}
    keys = tuple(str(item["key"]) for item in roadmap_slices(workspace, row.path))
    waiting: Dict[str, List[str]] = {}
    stored = spec_documents.read_payload(workspace, row.path) or {}
    for question in stored.get("open_questions") or []:
        if isinstance(question, dict) and question.get("slice") and not question.get("resolved"):
            waiting.setdefault(str(question["slice"]), []).append(str(question.get("question", "")))
    return {
        row.path: spec_completeness.RoadmapState(
            row.phase,
            row.title,
            keys,
            slice_questions={k: tuple(v) for k, v in waiting.items()},
        )
    }


#: How far a slice's change document has come; where several name one slice, the furthest wins.
_SLICE_PHASE_RANK = {
    spec_lifecycle.EXPLORING: 1,
    spec_lifecycle.APPROVED: 3,
    spec_lifecycle.ARCHIVED: 4,
}


async def slice_claims(
    session: AsyncSession, workspace: ProjectWorkspace, project_id: str
) -> Dict[str, Dict[str, SliceState]]:
    """`{roadmap path: {slice key: state}}` from every change document's roadmap link (F579).

    The link lives only in the change document's file, so each is read; derived on read, never
    stored, so archiving a slice's document moves its state with no second write.
    """
    from . import spec_reading

    rows = (
        (
            await session.execute(
                select(SpecDocument).where(
                    SpecDocument.project_id == project_id, SpecDocument.kind == "change-spec"
                )
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return {}
    payloads = await spec_reading.payloads_for_documents(session, workspace, [r.id for r in rows])
    claims: Dict[str, Dict[str, SliceState]] = {}
    for row in rows:
        link = (payloads.get(row.id) or {}).get("roadmap")
        if not isinstance(link, dict) or not link.get("document") or not link.get("slice"):
            continue
        slices = claims.setdefault(str(link["document"]), {})
        key = str(link["slice"])
        current = slices.get(key)
        if current is None or _SLICE_PHASE_RANK.get(row.phase, 0) > _SLICE_PHASE_RANK.get(
            current.phase, 0
        ):
            slices[key] = SliceState(phase=row.phase, path=row.path, title=row.title)
    return claims


async def link_roadmap_slice(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    document: SpecDocument,
    roadmap_path: str,
    slice_key: str,
    *,
    actor: spec_lifecycle.Actor,
    replace: bool = False,
) -> bool:
    """Name the roadmap slice a change document built, at any phase (F674 backfill, vis-D9).

    A metadata write, not a content write: `save_document` refuses an approved or archived document
    whole, and this touches the `roadmap` field alone, so no requirement, digest or phase moves.
    Set-once: a document already naming a different slice is refused, since a moving link would
    move a slice's state silently. Returns False when the same link was already there. `replace`
    corrects a wrong link instead: a tidy act (`spec_tidy`), recorded and listed for the operator,
    so the move is not silent.
    """
    if document.kind != "change-spec":
        raise SaveRefusedError(
            "only a change document names the roadmap slice it specifies",
            code="not_a_change_document",
            field_path="roadmap",
        )
    roadmap = await spec_lifecycle.get_document(session, document.project_id, roadmap_path)
    if roadmap is None or roadmap.kind != "roadmap":
        raise SaveRefusedError(
            f"{roadmap_path} is not a roadmap of this project",
            code="roadmap_not_found",
            field_path="roadmap.document",
        )
    if roadmap.phase != spec_lifecycle.APPROVED:
        # F705: the rule a proposal holds (`spec_completeness._roadmap_link_findings`). A link
        # accepted here to an unapproved roadmap refused the change's own re-proposal later.
        raise SaveRefusedError(
            f"{roadmap.path} is {roadmap.phase}; a change names a roadmap slice only once that "
            "roadmap is approved",
            code="roadmap_not_approved",
            field_path="roadmap.document",
        )
    keys = [str(item["key"]) for item in roadmap_slices(workspace, roadmap.path)]
    if slice_key not in keys:
        raise SaveRefusedError(
            f"{roadmap.path} has no slice {slice_key!r}; its slices are: {', '.join(keys)}",
            code="roadmap_slice_unknown",
            field_path="roadmap.slice",
        )
    content = spec_documents.read_document(workspace, document.path)
    stored = spec_documents.parse_stored(content)
    if stored is None:
        raise SaveRefusedError(
            f"{document.path} holds no payload to link", code="document_unreadable"
        )
    link = {"document": roadmap.path, "slice": slice_key}
    current = stored.get("roadmap")
    if current == link:
        return False
    if current and not replace:
        named = (
            f"slice {current.get('slice')!r} of {current.get('document')}"
            if isinstance(current, dict)
            else "another roadmap slice"
        )
        raise SaveRefusedError(
            f"{document.path} already names {named}; reopen it to change its slice",
            code="roadmap_link_differs",
            field_path="roadmap",
        )
    stored["roadmap"] = link
    rewritten = spec_documents.write_payload(
        workspace, document.path, stored, spec_documents.parse_hub(content)
    )
    document.content_digest = spec_lifecycle.digest(rewritten)
    await spec_lifecycle.record_event(
        session,
        document,
        kind="roadmap_link",
        actor=actor,
        detail={**link, **({"previous": current} if current else {})},
    )
    return True


async def _unclaimed_slices(
    session: AsyncSession, workspace: ProjectWorkspace, project_id: str, payload: SpecPayload
) -> List[spec_completeness.Finding]:
    """A change document naming no slice, while an approved roadmap has slices nobody claims
    (F674): a note (`NOTE_CODES`), neither a refusal nor a gap. A change that is no slice has no way
    to answer it, so as a gap it made every unrelated approval need Approve anyway (F704). Told to
    the author in a save's `warnings` only (F1123), never to the operator at approval."""
    if payload.kind != "change-spec" or payload.roadmap is not None:
        return []
    roadmaps = (
        (
            await session.execute(
                select(SpecDocument).where(
                    SpecDocument.project_id == project_id,
                    SpecDocument.kind == "roadmap",
                    SpecDocument.phase == spec_lifecycle.APPROVED,
                )
            )
        )
        .scalars()
        .all()
    )
    if not roadmaps:
        return []
    claims = await slice_claims(session, workspace, project_id)
    findings = []
    for roadmap in roadmaps:
        claimed = claims.get(roadmap.path, {})
        open_keys = [
            str(item["key"])
            for item in roadmap_slices(workspace, roadmap.path)
            if str(item["key"]) not in claimed
        ]
        if open_keys:
            findings.append(
                spec_completeness.Finding(
                    "roadmap_slice_unclaimed",
                    "roadmap",
                    f"the approved roadmap {roadmap.path} ({roadmap.title}) has slices no document "
                    f"names: {', '.join(open_keys)}. If this document specifies one, name it: "
                    f'"roadmap": {{"document": "{roadmap.path}", "slice": "<key>"}}',
                )
            )
    return findings


POOL_ENTRY_OUTSIDE_POOL = "pool_entry_outside_pool"


async def _pool_entry_warnings(
    session: AsyncSession, project_id: str, payload: SpecPayload
) -> List[spec_completeness.Finding]:
    """A task recommending a pool entry its builder's or checker's pool does not hold
    (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-its-pool`, FR-5): kept, and told
    naming the task and the entry. The profile is the task's own builder or checker, else the
    document's default; one that names no open agent has no pool to judge by, and its name draws
    its own warning."""
    from .agent_pool import entry_label, pools_by_agent
    from .db.models import Runner

    local = [t for t in payload.tasks if t.from_ is None and (t.builder_entry or t.checker_entry)]
    if not local:
        return []
    raw = payload_to_dict(payload)
    default_builder = spec_payload_module.default_builder(raw)
    default_checker = spec_payload_module.default_checker(raw)[0]
    agents = {
        agent.name: agent
        for agent in (
            await session.execute(
                select(Agent).where(Agent.project_id == project_id, Agent.lifecycle != "archived")
            )
        )
        .scalars()
        .all()
    }
    pools = await pools_by_agent(session, project_id, [a.id for a in agents.values()])
    findings: List[spec_completeness.Finding] = []
    for task in local:
        for role, profile, recommended in (
            ("builder", task.builder or default_builder, task.builder_entry),
            ("checker", task.checker or task.reviewer or default_checker, task.checker_entry),
        ):
            agent = agents.get(profile or "")
            if recommended is None or agent is None:
                continue
            held = {(e.runner_id, e.effort) for e in pools.get(agent.id, [])}
            if (recommended.runner_id, recommended.effort or None) in held:
                continue
            runner = await session.get(Runner, recommended.runner_id)
            if runner is not None and runner.project_id != project_id:
                runner = None
            label = (
                f"{entry_label(runner, recommended.effort)} on runner {runner.name}"
                if runner is not None
                else f"runner {recommended.runner_id!r}, which this project does not have"
            )
            findings.append(
                spec_completeness.Finding(
                    POOL_ENTRY_OUTSIDE_POOL,
                    f"tasks.{task.key}.{role}_entry",
                    f"task {task.key!r} recommends {label} for its {role}, which is not in "
                    f"{agent.name}'s pool; Build will run it on {agent.name}'s default unless "
                    "the entry is added to the pool first",
                )
            )
    return findings


#: Findings that are told and never gate (F704, "warn, don't gate"): neither a refusal nor a gap the
#: operator must approve over. A proposal returns them among its warnings; an approval records them
#: as the phase event's `notes` and answers them as `approval_notes`.
NOTE_CODES = frozenset(
    {
        "roadmap_slice_unclaimed",
        spec_capability_links.CAPABILITY_UNNAMED,
        # Approve has always passed these three without stopping; under one list they are notes,
        # shown everywhere and never affecting the verdict (FR-10).
        "import_not_approved",
        "delivery_unanswered",
        "delivery_flow_incomplete",
        # Advisory since they were written: told on a save and a Check, never a gate.
        "test_only_task",
        "reviewer_undeclared",
        "recommended_people",
        # A recommended pool entry the profile's pool lacks (FR-5): the pool may change before
        # Build, and Build offers it only from the pool.
        POOL_ENTRY_OUTSIDE_POOL,
    }
)


def capability_link_notes(payload: SpecPayload) -> List[spec_completeness.Finding]:
    """`capability_unnamed` for a change naming no capability, existing or new: a note, so it is
    told on save and at approval and never stops either (FR-3; approvals are scarce)."""
    if payload.kind != "change-spec":
        return []
    link = payload.capabilities
    if link is not None and (link.changes or link.creates):
        return []
    note = spec_capability_links.unnamed_note()
    return [spec_completeness.Finding(note["code"], note["where"], note["message"])]


@dataclass(frozen=True)
class PhaseFindings:
    """What an approval finds: refusals, which nothing passes, gaps, which the
    operator may approve over (approve-lists-what-is-missing-and-can-approve-anyway, FR-2/3),
    notes, which gate nothing (`NOTE_CODES`), and the gaps already acknowledged."""

    refusals: List[Dict[str, Any]]
    gaps: List[Dict[str, Any]]
    notes: List[Dict[str, Any]] = field(default_factory=list)
    acknowledged: List[Dict[str, Any]] = field(default_factory=list)
    guards: List[Dict[str, Any]] = field(default_factory=list)


def _stored_payload(workspace: ProjectWorkspace, document: SpecDocument) -> SpecPayload:
    """The document's payload on disk, validated.

    A document whose file carries no payload, or one that no longer validates, raises
    `SaveRefusedError`: there is nothing to check.
    """
    stored = spec_documents.read_payload(workspace, document.path)
    if stored is None:
        raise SaveRefusedError(
            "this document carries no payload to check; it has not been written by the Hub",
            code="no_payload",
        )
    try:
        return validate_payload(stored)
    except PayloadError as exc:
        raise SaveRefusedError(str(exc), code="payload_invalid", field_path=exc.field) from exc


def _steps_skipped(
    workspace: ProjectWorkspace, document: SpecDocument
) -> List[spec_completeness.Finding]:
    """The project's journey steps after a change document's recorded step (FR-2)."""
    if not spec_journey.has_journey(document):
        return []
    ahead = spec_journey.skipped(document.size, document.step, spec_journey.load(workspace))
    if not ahead:
        return []
    sized = f"size {document.size}" if document.size else "no size, so every step"
    # The way out, named (F574): a document written whole in one go never moves its step, so it
    # meets this on every approval. The journey call records where it really stands.
    last = ahead[-1]
    # The full route (F730): without `/api/v1/projects/{id}` it named nothing callable.
    routes = f"POST /api/v1/projects/{document.project_id}/project/documents"
    # Only an exploring document's step moves (F752); on any other the journey call alone answers
    # 409 `no_journey`.
    back = (
        ""
        if document.phase == spec_lifecycle.EXPLORING
        else f"send it back first, {routes}/phase?path={document.path}&to=exploring, then "
    )
    return [
        spec_completeness.Finding(
            "steps_skipped",
            "step",
            f"the document is at step {document.step!r}; this project's journey ({sized}) goes "
            f"on to {', '.join(ahead)}, which it never reached. If it already holds what those "
            f"steps produce, record that: {back}{routes}/journey?path={document.path} "
            f'{{"step": "{last}"}} (the step control on its phase bar)',
        )
    ]


async def _amendments_unreviewed(
    session: AsyncSession, document: SpecDocument
) -> List[spec_completeness.Finding]:
    """Amendments a tester made that the operator has not reviewed (tester-amends FR-8): a gap."""
    from . import spec_amendments

    pending = [
        a for a in await spec_amendments.list_amendments(session, document) if not a.reviewed
    ]
    if not pending:
        return []
    named = ", ".join(f"{a.op} {a.target}" for a in pending[:3])
    more = f" and {len(pending) - 3} more" if len(pending) > 3 else ""
    return [
        spec_completeness.Finding(
            "amendments_unreviewed",
            "amendments",
            f"{len(pending)} amendment{'s' if len(pending) != 1 else ''} not reviewed by the "
            f"operator: {named}{more}",
        )
    ]


async def _vault_warnings(
    session: AsyncSession, workspace: ProjectWorkspace, document: SpecDocument
) -> List[spec_completeness.Finding]:
    """Each warning the vault has on the document's requirements, as a `vault_warning` gap
    (`a-requirement-is-checked-against-what-the-vault-recorded` FR-5): never a refusal, and a
    vault that cannot be read reports nothing rather than stopping a phase move."""
    from . import vault_spec_check

    try:
        warnings = await vault_spec_check.warnings_for(
            session, workspace, document.project_id, document.path
        )
    except Exception:  # noqa: BLE001 -- warnings, never gates
        logger.warning("vault warnings could not be read for %s", document.path, exc_info=True)
        return []
    return [
        spec_completeness.Finding(
            "vault_warning", f"requirements[{warning['index']}]", warning["message"]
        )
        for warning in warnings
    ]


async def _pre_mortem_gap(
    session: AsyncSession, document: SpecDocument
) -> List[spec_completeness.Finding]:
    """The `pre_mortem_unanswered` gap while the newest written firing of either pre-mortem pass
    has unanswered findings (`the-spec-process-uses-what-the-hub-already-knows` FR-5; the passes
    add up, `the-pre-mortem-is-grounded-in-this-project-s-past-failures` FR-5): a gap the operator
    may approve over, never a refusal, and nothing with no written pre-mortem or every finding
    answered."""
    from . import pre_mortem

    try:
        current = await pre_mortem.open_findings(session, document.project_id, document.id)
    except Exception:  # noqa: BLE001 -- a gap, never a gate
        logger.warning("pre-mortem answers could not be read for %s", document.path, exc_info=True)
        return []
    open_count = sum(len(found.unanswered) for found in current)
    total = sum(len(found.findings) for found in current)
    current = [found for found in current if found.unanswered]
    if not current:
        return []
    lines = [f"{open_count} of {total} pre-mortem findings unanswered:"]
    for found in current:
        lines.append(
            f"{pre_mortem.PASS_TITLES[found.pass_]} (firing '{found.firing.id}'), "
            f"{len(found.unanswered)} of {len(found.findings)}:"
        )
        for number in found.unanswered:
            item = found.findings[number - 1]
            kind = f", kind {item['kind']}" if item.get("kind") else ""
            cites = f" (cites: {', '.join(item['cites'])})" if item.get("cites") else ""
            lines.append(
                f"{number}. [{item.get('requirement') or 'no requirement'}{kind}] "
                f"{item.get('story', '')}{cites}"
            )
        lines.append(
            f"The author answers each with a note of what it did: "
            f'answer_pre_mortem(path="{document.path}", firing="{found.firing.id}", '
            "note=..., finding=<number>)."
        )
    return [spec_completeness.Finding("pre_mortem_unanswered", "pre_mortem", "\n".join(lines))]


async def phase_findings(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    document: SpecDocument,
    to_phase: str,
) -> PhaseFindings:
    """Every finding for `to_phase`, as refusals and gaps (FR-2, FR-3): `readiness`, unchanged.

    A payload that is missing or invalid raises `SaveRefusedError`, a refusal.
    """
    if to_phase != spec_lifecycle.APPROVED:
        return PhaseFindings([], [])
    report = await readiness(session, workspace, document, _stored_payload(workspace, document))
    return PhaseFindings(
        report.refusals, report.gaps, report.notes, report.acknowledged, report.guards
    )


async def check(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    document: SpecDocument,
) -> Readiness:
    """The document's readiness over the stored payload: the same `readiness` a save and Approve
    use, and nothing moved (`exploring-ends-at-an-approved-plan`, FR-1).

    Read-only: no phase, file, digest or event is written, so the operator can check at any time
    while an agent keeps saving. A document whose file carries no payload, or one that no longer
    validates, raises `SaveRefusedError`: there is nothing to check.
    """
    return await readiness(session, workspace, document, _stored_payload(workspace, document))


async def rerender_phase(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    document: SpecDocument,
) -> None:
    """Rewrite the file's hub block so it matches the row's phase, rigor, step and size.

    The block in the file is a copy for whoever reads it, never the authority. It is refreshed
    here so the two do not disagree — but if this fails, the row is still what counts. Called
    after a phase move, a rigor change and a journey move (FR-10).
    """
    content = spec_documents.read_document(workspace, document.path)
    stored = spec_documents.parse_stored(content)
    if stored is None:
        return
    rewritten = spec_documents.serialize(stored, hub_block(document, content))
    if rewritten != content:
        spec_documents.write_document(workspace, document.path, rewritten)
    document.content_digest = spec_lifecycle.digest(rewritten)


def hub_block(document: SpecDocument, content: Optional[str] = None) -> Dict[str, Any]:
    """The row's copy for the stored file (FR-1): phase, step and size. Rigor retired
    (`amendments-main-watch-and-the-next-slice`, D3), so a document no longer states one.

    The document's builds (`spec_documents.HUB_BUILDS`) are carried across from *content*, the
    file being rewritten: `builds.record_in_document` writes them, and no other rewrite of the
    block may drop them."""
    block: Dict[str, Any] = {
        "phase": document.phase,
        "step": document.step,
        "size": document.size,
    }
    carried = spec_documents.parse_hub(content).get(spec_documents.HUB_BUILDS)
    if carried:
        block[spec_documents.HUB_BUILDS] = carried
    return block


async def render_page(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    path: str,
    content: str,
    document: Optional[SpecDocument],
) -> Optional[str]:
    """The page a stored document shows, rendered on read (FR-2), or ``None`` with no payload.

    The same render a save produced before storage moved to JSON, with the corpus navigation a
    reindex used to write in when the index files the document. The phase comes from the row
    where there is one, else from the file's hub block.
    """
    stored = spec_documents.parse_stored(content)
    if stored is None:
        return None
    try:
        payload = validate_payload(stored)
    except PayloadError:
        return None
    identifiers, _ = spec_identity.read_identity(stored)
    hub = spec_documents.parse_hub(content)
    phase = document.phase if document is not None else hub.get("phase") or spec_lifecycle.EXPLORING
    corpus = None
    manifest, _, _ = spec_documents.read_index(workspace)
    if manifest is not None and path in manifest.by_path():
        summaries = spec_documents.corpus_summaries(workspace, manifest)
        corpus = spec_documents.build_corpus_context(manifest, path, summaries)
    # The gaps its author or the operator left on purpose, beside the payload (FR-5).
    acknowledged = (
        (await readiness(session, workspace, document, payload)).acknowledged
        if document is not None
        else []
    )
    return render_document(
        payload,
        identifiers,
        phase=phase,
        stored_payload=stored,
        acknowledged=acknowledged,
        corpus=corpus,
        slice_of=slice_of(workspace, payload),
        # A roadmap's page says where each slice stands (F579); only a read can, since the state
        # is the slice documents' phase now.
        slice_states=(
            (await slice_claims(session, workspace, document.project_id)).get(path, {})
            if payload.kind == "roadmap" and document is not None
            else None
        ),
    )


async def rerender_corpus(
    session: AsyncSession,
    workspace: ProjectWorkspace,
    manifest: Manifest,
    rows: List[SpecDocument],
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Rewrite every document whose stored file no longer matches what the Hub would write.

    corpus-aware-documents §4, after `a-spec-document-is-stored-as-its-payload`: corpus
    navigation and child maps are rendered when a document is read (FR-2), so they are never
    stale in a file. What a rebuild can still find stale is the file's hub block (a phase moved
    while the write failed) or its layout (a file written by hand). Each candidate's bytes are
    compared against what the Hub would write and only a real difference is written (design D2).

    Driven from each file's own payload (design D6), never the database, so this works
    identically for a document the Hub created and one that arrived by clone. A document whose
    file carries no readable payload is skipped and reported, never guessed at (design D6).
    """
    by_path = {row.path: row for row in rows}
    actor = spec_lifecycle.Actor(kind="system", name="reindex")

    rerendered: List[str] = []
    skipped: List[Dict[str, Any]] = []

    for entry in manifest.documents:
        current = spec_documents.read_document(workspace, entry.path)
        if current is None:
            skipped.append({"path": entry.path, "reason": "file_missing"})
            continue
        problem = spec_documents.payload_problem(current)
        if problem is not None:
            skipped.append(
                {"path": entry.path, "reason": "no_readable_payload", "message": problem}
            )
            continue
        stored = spec_documents.parse_stored(current)
        assert stored is not None  # `payload_problem` answered None

        # The page's corpus navigation is rendered on read now (FR-2), so what a rebuild can find
        # stale in the file is its hub block or its layout. A path filed in the manifest always
        # has a row today (`build_index` only files documents that are both on disk and known to
        # the Hub); a rowless one keeps the block it carries.
        document = by_path.get(entry.path)
        hub = (
            hub_block(document, current)
            if document is not None
            else spec_documents.parse_hub(current)
        )
        rendered = spec_documents.serialize(stored, hub)
        if rendered == current:
            continue

        try:
            spec_documents.write_document(workspace, entry.path, rendered)
        except OSError as exc:
            # F434 (D6): one file that cannot be written is reported and the rest go on. Its
            # digest does not advance and no event is recorded, because nothing new was written.
            skipped.append({"path": entry.path, "reason": "write_failed", "message": str(exc)})
            continue
        rerendered.append(entry.path)

        # A document with no row has no digest to update and nothing to attribute the event
        # to — it is re-rendered too (design D7), just without either.
        if document is not None:
            document.content_digest = spec_lifecycle.digest(rendered)
            await spec_lifecycle.record_event(
                session,
                document,
                kind="rerendered",
                actor=actor,
                detail={"path": entry.path},
            )

    return rerendered, skipped
