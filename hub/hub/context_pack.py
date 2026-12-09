"""The lessons a task's briefing carries, chosen for that task, and the log of every choice
(`each-task-s-briefing-carries-the-few-items-that-matter`, D1, D4, D5, D6, D7 and the Contract).

A deterministic function the briefing composers call while they compose (D1): no model, no job,
nothing to wait for. For a build run it selects the lessons whose trigger matches the task -- a
trigger path matching one of the task's declared files, a trigger capability among those its
specification document changes, or, on a rebuild after a send-back, a trigger reason class equal to
that send-back's (D4) -- keeps only promoted lessons and candidates whose challenge stood (FR-2),
ranks them and keeps three (FR-3). A review run is shown exactly what the task's latest build entry
was shown (D7); it makes no selection of its own.

`context_pushes` is the one record of what a build was shown: every push, every matching lesson
skipped and why, and, when nothing was pushed, why not (FR-8). "Shown again" and the reviewer's
lessons both read it. All the text is rendered here, by `briefing_lines` and `review_lines`; the
composers never write the wording themselves.

Knowledge delivery is an aid: any failure to read or match lessons answers a pack with `failed` set
and no lessons, so the briefing goes out without the section (FR-11), and `record` never raises.

The pack also carries the vault facts the task's requirements cite
(`builders-and-reviewers-get-the-facts-their-requirements-cite`): every fact cited by an active
requirement the task serves, read from its document's payload as it stands (FR-3), with its claim,
source pointer and the vault's warning (FR-2, FR-4), rendered by `fact_lines` under a budget of its
own (FR-9) and logged in `context_pushes` as `item_kind` `fact` rows (FR-7). A review is shown the
facts the latest build was shown (FR-6). Reading them fails open apart from the lessons: the pack's
`facts_failed` is set, the section left out, and a failed row recorded (FR-10).
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import lessons, project_workspace, spec_documents, vault
from .db.models import (
    ContextPush,
    ContextPushUse,
    InboundQueueEntry,
    SpecDocument,
    SpecRequirement,
    Task,
    TaskRequirementLink,
    TaskTransition,
)

logger = logging.getLogger(__name__)

SECTION_HEADING = "## Shown because"
REVIEW_HEADING = "## Lessons the builder was shown — check they were followed"
#: The most characters either section takes, heading included (FR-5).
SECTION_LIMIT = 2500
#: The most lessons a build run is shown (FR-3).
CAP = 3

BUILD, REVIEW = "build", "review"
PUSHED, SKIPPED, NONE, FAILED = "pushed", "skipped", "none", "failed"
PATH, CAPABILITY, REASON_CLASS = "path", "capability", "reason_class"
DIMENSIONS = (PATH, CAPABILITY, REASON_CLASS)

# Why a matching lesson was not pushed, and why a briefing carried none.
OVER_CAP = "over_cap"
UNCHALLENGED = "unchallenged"
NO_TRIGGER_SIGNALS = "no_trigger_signals"
NOTHING_MATCHED = "nothing_matched"
ALL_INELIGIBLE = "all_ineligible"
BUILDER_SELECTION_FAILED = "builder_selection_failed"
NO_BUILD_ENTRY = "no_build_entry"
SELECTION_FAILED = "selection_failed"

_PROMOTED, _CANDIDATE, _REJECTED, _RETIRED = "promoted", "candidate", "rejected", "retired"
#: How `matched_value` joins the values of a lesson that matched on more than one dimension.
_VALUE_SEPARATOR = "; "
_CUT = "…"

#: The cited-facts section (`builders-and-reviewers-get-the-facts-their-requirements-cite`).
FACTS_HEADING = "## Facts your requirements cite"
FACTS_REVIEW_HEADING = f"{FACTS_HEADING} — check the work respects them"
#: The most characters the facts section takes, heading included, apart from the lessons' (FR-9).
FACTS_LIMIT = 2500
#: `context_pushes.item_kind` of a fact's row; a lesson's row leaves it null.
FACT = "fact"
FACTS_FAILED = "facts_failed"


@dataclass
class PackItem:
    lesson_id: str
    rank: int
    state: str
    matched: List[str]
    matched_value: str
    shown_again: bool = False
    rule: str = ""
    reason: str = ""
    #: The send-back's reason class a repeated lesson is shown again after, where there is one.
    again_after: Optional[str] = None


@dataclass
class Skip:
    lesson_id: str
    reason: str
    matched: List[str]
    matched_value: str


@dataclass
class FactItem:
    """One cited fact as a briefing lists it: the identifiers of the served requirements citing
    it, its claim (None when missing or held on another machine), its citations, and the vault's
    warnings on it, each `{kind, message}`."""

    fact_id: str
    requirement_ids: List[str]
    claim: Optional[str] = None
    citations: List[Dict[str, Any]] = field(default_factory=list)
    warnings: List[Dict[str, str]] = field(default_factory=list)
    #: Set when the section is fitted to its budget: False when listed by id and requirement only.
    shown_in_full: bool = True

    @property
    def warning_kind(self) -> Optional[str]:
        return self.warnings[0]["kind"] if self.warnings else None


@dataclass
class Pack:
    lessons: List[PackItem] = field(default_factory=list)
    skips: List[Skip] = field(default_factory=list)
    none_reason: Optional[str] = None
    failed: Optional[str] = None
    #: The cited facts the briefing lists, in requirement order.
    facts: List[FactItem] = field(default_factory=list)
    #: Why reading the cited facts failed, when it did (FR-10).
    facts_failed: Optional[str] = None


# --- matching (D4) -------------------------------------------------------------------------------


def _norm(path: str) -> str:
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _glob_regex(pattern: str) -> "re.Pattern[str]":
    """*pattern* as a regular expression: `**` crosses directories, `*` and `?` do not."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _stem(pattern: str) -> str:
    """The directories of *pattern* before its first wildcard, with a trailing `/`, or the whole
    path when it has none."""
    parts = pattern.split("/")
    for index, part in enumerate(parts):
        if any(ch in part for ch in "*?["):
            return "/".join(parts[:index]) + "/" if index else ""
    return pattern


def _beneath(inner: str, outer: str) -> bool:
    """Whether *inner* is *outer* or lies beneath it as a directory."""
    outer = outer.rstrip("/")
    return bool(outer) and (inner.rstrip("/") == outer or inner.startswith(outer + "/"))


def path_matches(trigger: str, declared: str) -> bool:
    """Whether a lesson's trigger path matches a task's declared file (D4): the glob matches it,
    or one is a directory prefix of the other."""
    trigger, declared = _norm(trigger), _norm(declared)
    if not trigger or not declared:
        return False
    if _glob_regex(trigger).match(declared.rstrip("/")):
        return True
    stem = _stem(trigger)
    if stem != trigger:
        # A glob: a declared directory the glob's fixed part lies beneath matches it.
        return bool(stem) and declared.endswith("/") and _beneath(stem, declared)
    return _beneath(declared, trigger) or _beneath(trigger, declared)


def _capability_key(path: str) -> str:
    path = _norm(path).rstrip("/")
    return path[: -len("/spec.json")] if path.endswith("/spec.json") else path


def _match(
    trigger: Dict[str, Any],
    files: Sequence[str],
    capabilities: Sequence[str],
    reason_class: Optional[str],
) -> Tuple[List[str], List[str]]:
    """The dimensions a lesson's trigger matches the task on, and the task's value for each."""
    dimensions: List[str] = []
    values: List[str] = []
    paths = trigger.get("paths") or []
    hit = next((f for f in files for p in paths if path_matches(p, f)), None)
    if hit is not None:
        dimensions.append(PATH)
        values.append(hit)
    capability = trigger.get("capability")
    if capability:
        key = _capability_key(capability)
        found = next((c for c in capabilities if _capability_key(c) == key), None)
        if found is not None:
            dimensions.append(CAPABILITY)
            values.append(found)
    if reason_class and reason_class in (trigger.get("reason_classes") or []):
        dimensions.append(REASON_CLASS)
        values.append(reason_class)
    return dimensions, values


def _ineligible(block: Dict[str, Any]) -> Optional[str]:
    """Why a lesson may not be pushed, or None when it may (FR-2)."""
    state = block.get("state")
    if state == _PROMOTED:
        return None
    if state == _CANDIDATE:
        verdict = (block.get("challenge") or {}).get("verdict")
        return None if verdict == "stand" else UNCHALLENGED
    return state if state in (_REJECTED, _RETIRED) else str(state)


# --- what the task brings -------------------------------------------------------------------------


async def _document_scope(db: AsyncSession, task: Task) -> Tuple[List[str], List[str]]:
    """The files *task*'s spec task declares and the capabilities its document changes, from the
    document's payload. Neither for a task of no document. Raises what reading it raises."""
    if not task.spec_document_id:
        return [], []
    document = await db.get(SpecDocument, task.spec_document_id)
    if document is None:
        return [], []
    workspace = await project_workspace.resolve_project_workspace(db, task.project_id)
    payload = await asyncio.to_thread(spec_documents.read_payload, workspace, document.path) or {}
    files: List[str] = []
    for entry in payload.get("tasks") or []:
        if (
            isinstance(entry, dict)
            and task.spec_task_key
            and entry.get("key") == task.spec_task_key
        ):
            files = [p for p in entry.get("files") or [] if isinstance(p, str)]
            break
    link = payload.get("capabilities")
    changes = link.get("changes") if isinstance(link, dict) else None
    return files, [c for c in changes or [] if isinstance(c, str)]


async def _send_back_class(db: AsyncSession, project_id: str, task_id: str) -> Optional[str]:
    """The reason class of the task's latest send-back, or None for a task never sent back: a
    build run briefed after one is a rebuild."""
    return await db.scalar(
        select(TaskTransition.reason_class)
        .where(
            TaskTransition.project_id == project_id,
            TaskTransition.task_id == task_id,
            TaskTransition.to_status == "revision_needed",
        )
        .order_by(TaskTransition.sequence.desc())
        .limit(1)
    )


async def _latest_build_rows(db: AsyncSession, project_id: str, task_id: str) -> List[ContextPush]:
    """Every row of the task's most recent build briefing, in the order written; none for a task
    never briefed for a build (D7)."""
    latest = await db.scalar(
        select(ContextPush)
        .where(
            ContextPush.project_id == project_id,
            ContextPush.task_id == task_id,
            ContextPush.role == BUILD,
        )
        .order_by(ContextPush.sequence.desc())
        .limit(1)
    )
    if latest is None:
        return []
    query = select(ContextPush).where(
        ContextPush.project_id == project_id,
        ContextPush.task_id == task_id,
        ContextPush.role == BUILD,
    )
    if latest.entry_id is not None:
        query = query.where(ContextPush.entry_id == latest.entry_id)
    else:
        query = query.where(ContextPush.entry_id.is_(None), ContextPush.run_id == latest.run_id)
    return list((await db.execute(query.order_by(ContextPush.sequence))).scalars().all())


def _rank(found: List[Tuple[Dict[str, Any], List[str], List[str]]]) -> None:
    """Order *found* in place (FR-3): promoted before candidates, then more dimensions matched,
    then the more recently validated, then by id, so the same input always gives the same order."""
    found.sort(key=lambda f: f[0]["id"])
    found.sort(key=lambda f: f[0]["lesson"].get("last_validated") or "", reverse=True)
    found.sort(key=lambda f: (0 if f[0]["lesson"]["state"] == _PROMOTED else 1, -len(f[1])))


def matching_lessons(
    kept: Iterable[Dict[str, Any]],
    files: Sequence[str],
    capabilities: Sequence[str],
    reason_class: Optional[str] = None,
) -> Tuple[
    List[Tuple[Dict[str, Any], List[str], List[str]]],
    List[Tuple[Dict[str, Any], List[str], List[str], str]],
]:
    """The lessons of *kept* (`vault.list_lessons`) whose trigger matches *files*, *capabilities*
    or *reason_class*, archived ones left out: the eligible ones ranked (FR-2, FR-3), each as
    `(entry, dimensions, values)`, and the ineligible ones with why. The one matcher the briefing
    and the pre-mortem's history (`pre_mortem_history`) share."""
    eligible: List[Tuple[Dict[str, Any], List[str], List[str]]] = []
    ineligible: List[Tuple[Dict[str, Any], List[str], List[str], str]] = []
    for entry in kept:
        if entry.get("archived"):
            continue
        block = entry["lesson"]
        dimensions, values = _match(block.get("trigger") or {}, files, capabilities, reason_class)
        if not dimensions:
            continue
        why = _ineligible(block)
        if why is None:
            eligible.append((entry, dimensions, values))
        else:
            ineligible.append((entry, dimensions, values, why))
    _rank(eligible)
    return eligible, ineligible


async def build_pack(
    db: AsyncSession, project_id: str, project_root: Path, private_root: Path, task: Task
) -> Pack:
    """The lessons a build run on *task* is shown, ranked, with every matching lesson not shown
    and why, or why none is. Never raises: a failure answers `failed` and no lessons (FR-11)."""
    try:
        pack = await _build_pack(db, project_id, project_root, private_root, task)
    except Exception as exc:  # noqa: BLE001 -- the briefing goes out without the section
        logger.warning("context pack selection failed for %s", task.id, exc_info=True)
        pack = Pack(failed=f"{SELECTION_FAILED}: {type(exc).__name__}: {exc}"[:500])
    await _attach_build_facts(db, (project_root, private_root), task, pack)
    return pack


async def _build_pack(
    db: AsyncSession, project_id: str, project_root: Path, private_root: Path, task: Task
) -> Pack:
    document_files, capabilities = await _document_scope(db, task)
    files = list(dict.fromkeys([*(task.declared_files or []), *document_files]))
    reason_class = await _send_back_class(db, project_id, task.id)
    if not files and not capabilities and not reason_class:
        return Pack(none_reason=NO_TRIGGER_SIGNALS)

    kept = await asyncio.to_thread(vault.list_lessons, project_root, private_root)
    eligible, ineligible = matching_lessons(kept, files, capabilities, reason_class)
    if not eligible and not ineligible:
        return Pack(none_reason=NOTHING_MATCHED)

    previous = {
        row.lesson_id
        for row in await _latest_build_rows(db, project_id, task.id)
        if row.outcome == PUSHED
    }
    pack = Pack()
    for index, (entry, dimensions, values) in enumerate(eligible):
        value = _VALUE_SEPARATOR.join(values)
        if index >= CAP:
            pack.skips.append(Skip(entry["id"], OVER_CAP, dimensions, value))
            continue
        block = entry["lesson"]
        again = entry["id"] in previous
        pack.lessons.append(
            PackItem(
                lesson_id=entry["id"],
                rank=index + 1,
                state=block["state"],
                matched=dimensions,
                matched_value=value,
                shown_again=again,
                rule=block.get("rule") or "",
                reason=block.get("reason") or "",
                again_after=reason_class if again else None,
            )
        )
    for entry, dimensions, values, why in sorted(ineligible, key=lambda f: f[0]["id"]):
        pack.skips.append(Skip(entry["id"], why, dimensions, _VALUE_SEPARATOR.join(values)))
    if not pack.lessons:
        pack.none_reason = ALL_INELIGIBLE
    return pack


# --- the review run (D7) -------------------------------------------------------------------------


async def _roots(db: AsyncSession, project_id: str) -> Tuple[Path, Path]:
    workspace = await project_workspace.resolve_project_workspace(db, project_id)
    settings = await vault.get_settings(db, project_id)
    return workspace.root, Path(settings["effective_private_location"])


async def review(db: AsyncSession, project_id: str, task: Task) -> Pack:
    """What a review run on *task* is shown: the pushed lessons of the task's latest build entry,
    in their rank, with no selection of its own. None when that build was shown none (its reason
    carried over), when its selection failed (`builder_selection_failed`), or when the task has no
    build entry. With them, the facts that build was shown, as the vault holds them now (FR-6 of
    `builders-and-reviewers-get-the-facts-their-requirements-cite`). Never raises."""
    pack = await _review_lessons(db, project_id, task)
    await _attach_review_facts(db, project_id, task, pack)
    return pack


async def _review_lessons(db: AsyncSession, project_id: str, task: Task) -> Pack:
    try:
        rows = [r for r in await _latest_build_rows(db, project_id, task.id) if r.item_kind is None]
        if not rows:
            return Pack(none_reason=NO_BUILD_ENTRY)
        if any(row.outcome == FAILED for row in rows):
            return Pack(none_reason=BUILDER_SELECTION_FAILED)
        pushed = sorted((r for r in rows if r.outcome == PUSHED), key=lambda r: r.rank or 0)
        if not pushed:
            reason = next((r.reason for r in rows if r.outcome == NONE and r.reason), None)
            return Pack(none_reason=reason or ALL_INELIGIBLE)
        blocks = await _blocks(db, project_id, [row.lesson_id for row in pushed])
        items = []
        for row in pushed:
            block = blocks.get(row.lesson_id or "") or {}
            items.append(
                PackItem(
                    lesson_id=row.lesson_id or "",
                    rank=row.rank or 0,
                    state=block.get("state") or "",
                    matched=list(row.matched or []),
                    matched_value=row.matched_value or "",
                    shown_again=row.shown_again,
                    rule=block.get("rule") or "",
                    reason=block.get("reason") or "",
                )
            )
        return Pack(lessons=items)
    except Exception as exc:  # noqa: BLE001 -- the review goes out without the section
        logger.warning("context pack review failed for %s", task.id, exc_info=True)
        return Pack(failed=f"{SELECTION_FAILED}: {type(exc).__name__}: {exc}"[:500])


async def _blocks(
    db: AsyncSession, project_id: str, lesson_ids: Iterable[Optional[str]]
) -> Dict[str, Dict[str, Any]]:
    """The current blocks of *lesson_ids*; an unreadable vault answers none, and the review then
    names the ids alone."""
    wanted = {i for i in lesson_ids if i}
    try:
        root, private = await _roots(db, project_id)
        kept = await asyncio.to_thread(vault.list_lessons, root, private)
    except Exception:  # noqa: BLE001 -- ids alone still let the reviewer vault_read them
        logger.warning("context pack could not read lessons for a review", exc_info=True)
        return {}
    return {entry["id"]: entry["lesson"] for entry in kept if entry["id"] in wanted}


async def review_pack(db: AsyncSession, project_id: str, task: Task) -> List[PackItem]:
    """The pushed rows of the task's latest build entry, as items (D7)."""
    return (await review(db, project_id, task)).lessons


async def for_build(db: AsyncSession, project_id: str, task: Task) -> Pack:
    """`build_pack` for a composer that holds only a session: the project's root and private vault
    location resolved here. Never raises (FR-11)."""
    try:
        root, private = await _roots(db, project_id)
    except Exception as exc:  # noqa: BLE001 -- the briefing goes out without the section
        logger.warning("context pack could not resolve the vault for %s", task.id, exc_info=True)
        pack = Pack(failed=f"{SELECTION_FAILED}: {type(exc).__name__}: {exc}"[:500])
        await _attach_build_facts(db, exc, task, pack)
        return pack
    return await build_pack(db, project_id, root, private, task)


async def for_briefing(
    db: AsyncSession, task: Optional[Task], *, is_review: bool
) -> Optional[Pack]:
    """The pack a run on *task* is briefed with: the review's (D7) or a fresh build selection.
    None when there is no task, so nothing is recorded."""
    if task is None:
        return None
    if is_review:
        return await review(db, task.project_id, task)
    return await for_build(db, task.project_id, task)


def lines_for(pack: Optional[Pack], *, is_review: bool) -> List[str]:
    """The section *pack* renders to in a briefing, with the blank line that separates it, or
    nothing."""
    if pack is None:
        return []
    lines = review_lines(pack.lessons) if is_review else briefing_lines(pack)
    facts = fact_lines(pack.facts, is_review=is_review)
    return [*([*lines, ""] if lines else []), *([*facts, ""] if facts else [])]


def role_of(is_review: bool) -> str:
    return REVIEW if is_review else BUILD


async def outside_flow_review(db: AsyncSession, task: Optional[Task]) -> Optional[Pack]:
    """What a review of hand-assigned work is shown in its turn context (D8); None for a task a
    loop or flow briefs, whose briefing carries it instead."""
    if task is None or task.loop_id:
        return None
    return await review(db, task.project_id, task)


# --- the cited facts (`builders-and-reviewers-get-the-facts-their-requirements-cite`) ------------


def _facts_failure(exc: BaseException) -> str:
    return f"{FACTS_FAILED}: {type(exc).__name__}: {exc}"[:500]


async def _cited(db: AsyncSession, task: Task) -> List[Tuple[str, List[str]]]:
    """Every fact cited by an active requirement *task* serves, linked by its spec's decomposition
    or by hand, each once with the identifiers of the requirements citing it, in requirement order
    (FR-3). Each requirement's `facts` are read from its document's payload as it stands, never
    from `spec_requirements.facts` (AW-311). Raises what reading raises."""
    served = (
        await db.execute(
            select(SpecRequirement.document_id, SpecRequirement.key, SpecRequirement.identifier)
            .join(TaskRequirementLink, TaskRequirementLink.requirement_id == SpecRequirement.id)
            .where(
                TaskRequirementLink.project_id == task.project_id,
                TaskRequirementLink.task_id == task.id,
                SpecRequirement.state == "active",
            )
        )
    ).all()
    if not served:
        return []
    by_document: Dict[str, Dict[str, str]] = {}
    for document_id, key, identifier in served:
        by_document.setdefault(document_id, {})[key] = identifier
    workspace = await project_workspace.resolve_project_workspace(db, task.project_id)
    # The task's own document first, then the others by id: the same links give the same order.
    order = sorted(by_document, key=lambda d: (d != task.spec_document_id, d))
    cited: Dict[str, List[str]] = {}
    for document_id in order:
        document = await db.get(SpecDocument, document_id)
        if document is None:
            raise LookupError(f"document {document_id} is not in the Hub")
        payload = await asyncio.to_thread(spec_documents.read_payload, workspace, document.path)
        if payload is None:
            raise LookupError(f"{document.path} has no readable payload")
        keys = by_document[document_id]
        for requirement in payload.get("requirements") or []:
            if not isinstance(requirement, dict) or requirement.get("key") not in keys:
                continue
            identifier = keys[requirement["key"]]
            for fact_id in requirement.get("facts") or []:
                if isinstance(fact_id, str) and fact_id:
                    named = cited.setdefault(fact_id, [])
                    if identifier not in named:
                        named.append(identifier)
    return list(cited.items())


def _fact_items(
    project_root: Path, private_root: Path, cited: Sequence[Tuple[str, List[str]]]
) -> List[FactItem]:
    """*cited* as items, each with its current claim, citations and the vault's warnings (FR-2,
    FR-4). Raises what reading the vault raises."""
    warnings = vault.fact_warnings(project_root, private_root, [f for f, _ in cited])
    items: List[FactItem] = []
    for fact_id, identifiers in cited:
        found = warnings.get(fact_id) or []
        missing = any(w["kind"] == "missing" for w in found)
        entry = None if missing else vault.read_entry(project_root, private_root, fact_id)
        items.append(
            FactItem(
                fact_id=fact_id,
                requirement_ids=list(identifiers),
                claim=(entry or {}).get("claim"),
                citations=list((entry or {}).get("citations") or []),
                warnings=[{"kind": w["kind"], "message": w["message"]} for w in found],
            )
        )
    return items


async def _attach_build_facts(db: AsyncSession, roots: Any, task: Task, pack: Pack) -> None:
    """Set *pack*'s facts to those *task*'s requirements cite, fitted to the section's budget, or
    `facts_failed` when reading them fails (FR-10). *roots* is the project's `(root, private)`,
    or the exception resolving them raised. Never raises."""
    try:
        cited = await _cited(db, task)
        if not cited:
            return
        if isinstance(roots, BaseException):
            raise roots
        pack.facts = await asyncio.to_thread(_fact_items, roots[0], roots[1], cited)
        _fit(pack.facts, is_review=False)
    except Exception as exc:  # noqa: BLE001 -- the briefing goes out without the section
        logger.warning("cited facts could not be read for %s", task.id, exc_info=True)
        pack.facts, pack.facts_failed = [], _facts_failure(exc)


async def _attach_review_facts(db: AsyncSession, project_id: str, task: Task, pack: Pack) -> None:
    """Set *pack*'s facts to those the task's latest build briefing was shown, each with its
    current claim and warning (FR-6); none when it was shown none. Never raises."""
    try:
        shown = [
            (row.fact_id, list(row.requirement_ids or []))
            for row in await _latest_build_rows(db, project_id, task.id)
            if row.item_kind == FACT and row.outcome == PUSHED and row.fact_id
        ]
        if not shown:
            return
        root, private = await _roots(db, project_id)
        pack.facts = await asyncio.to_thread(_fact_items, root, private, shown)
        _fit(pack.facts, is_review=True)
    except Exception as exc:  # noqa: BLE001 -- the review goes out without the section
        logger.warning("cited facts could not be read for a review of %s", task.id, exc_info=True)
        pack.facts, pack.facts_failed = [], _facts_failure(exc)


def _span(citation: Dict[str, Any]) -> str:
    start, end = citation.get("line_start"), citation.get("line_end")
    return f"line {start}" if start == end else f"lines {start}-{end}"


def _pointer(item: FactItem) -> str:
    """Where the fact is said: each citation's source id and line range (FR-2)."""
    cited = [
        f"{c['source']} {_span(c)}"
        for c in item.citations
        if isinstance(c, dict) and isinstance(c.get("source"), str)
    ]
    return f" (from {'; '.join(cited)})" if cited else ""


def _who(item: FactItem) -> str:
    return ", ".join(item.requirement_ids) or "a served requirement"


def _full_fact(item: FactItem) -> str:
    """A fact in full: its requirements, id, claim and pointer, then each warning (FR-2, FR-4). A
    missing fact's warning stands in place of its claim."""
    head = f"- {_who(item)}: **{item.fact_id}**"
    warnings = [f"Warning ({w['kind']}): {' '.join(w['message'].split())}" for w in item.warnings]
    if item.claim is None and item.warning_kind == "missing":
        return f"{head} — {warnings[0]}" + "".join(f"\n  {w}" for w in warnings[1:])
    claim = " ".join(item.claim.split()) if item.claim else "(its claim is not on this machine)"
    return f"{head} — {claim}{_pointer(item)}" + "".join(f"\n  {w}" for w in warnings)


def _fact_by_id(item: FactItem) -> str:
    """A fact by its id and requirement only (FR-9), its warning's kind kept."""
    kind = f" ({item.warning_kind})" if item.warning_kind else ""
    return f"- {_who(item)}: **{item.fact_id}**{kind} — vault_read it for the claim and source."


def _fact_frame(is_review: bool) -> Tuple[List[str], List[str]]:
    """The section's heading and introduction, and its closing line. Never words a warning as a
    reason to stop the work (FR-5)."""
    if is_review:
        return [
            FACTS_REVIEW_HEADING,
            "",
            "The builder's briefing for this round carried these vault facts, cited by the "
            "requirements this task serves; each is shown as the vault holds it now. Check the "
            "work against each requirement as approved, and that it respects these facts. Where "
            "the work conflicts with a fact, or with a fact's warning, mention the conflict in "
            "your verdict notes.",
            "",
        ], ["", "Where you checked the work against a fact, name its id in your verdict notes."]
    return [
        FACTS_HEADING,
        "",
        "The approved requirements this task serves cite these vault facts. Build to each "
        "requirement as approved. Where a fact carries a warning and the work conflicts with it, "
        "mention the conflict in your task notes. vault_read a fact's id for its card and source.",
        "",
    ], ["", "Where a fact shaped your work, name its id in your task notes or evidence."]


def _fitted(items: Sequence[FactItem], is_review: bool) -> Tuple[List[str], List[bool]]:
    """The section and which facts it shows in full: claims in full, in requirement order, until
    the budget runs out, then every further fact by id and requirement only (FR-9). No id is ever
    dropped, so ids alone beyond the budget run over it."""
    head, tail = _fact_frame(is_review)
    by_id = [_fact_by_id(i) for i in items]
    used = len("\n".join(head + tail))
    body: List[str] = []
    full: List[bool] = []
    fits = True
    for index, item in enumerate(items):
        rest = sum(len(line) + 1 for line in by_id[index + 1 :])
        whole = _full_fact(item)
        if fits and used + len(whole) + 1 + rest <= FACTS_LIMIT:
            line = whole
        else:
            fits, line = False, by_id[index]
        body.append(line)
        full.append(fits)
        used += len(line) + 1
    return head + body + tail, full


def _fit(items: Sequence[FactItem], *, is_review: bool) -> None:
    """Mark each of *items* shown in full or by id, as its section renders them."""
    for item, full in zip(items, _fitted(items, is_review)[1], strict=True):
        item.shown_in_full = full


def fact_lines(items: Sequence[FactItem], *, is_review: bool) -> List[str]:
    """The cited-facts section of a build (or review) briefing, or nothing when there is no fact
    to list (FR-1, FR-6, FR-11)."""
    if not items:
        return []
    return "\n".join(_fitted(items, is_review)[0]).split("\n")


# --- rendering ------------------------------------------------------------------------------------


def _because(item: PackItem) -> str:
    words = {
        PATH: "the declared file {}",
        CAPABILITY: "the capability {}",
        REASON_CLASS: "the send-back's reason class '{}'",
    }
    values = item.matched_value.split(_VALUE_SEPARATOR) if item.matched_value else []
    parts = [words.get(d, "{}").format(v) for d, v in zip(item.matched, values, strict=False)]
    line = "  Shown because it matches " + (", and ".join(parts) or "this task") + "."
    if item.shown_again:
        after = f" after the send-back ({item.again_after})" if item.again_after else ""
        line += f" Shown again{after}: the previous build run was shown it too."
    return line


def _cut(text: str, room: int) -> str:
    text = " ".join(text.split())
    if len(text) <= room:
        return text
    return text[: max(room - len(_CUT), 0)].rstrip() + _CUT if room > 0 else ""


def _render(
    heading: str, intro: str, items: Sequence[PackItem], closing: str, *, with_reason: bool
) -> List[str]:
    """The section: each lesson's head, rule, reason and match line, the rule and reason cut so
    the whole stays within SECTION_LIMIT (FR-5); ids are never cut."""

    def head(item: PackItem) -> str:
        label = " (candidate)" if item.state and item.state != _PROMOTED else ""
        return f"- **{item.lesson_id}**{label}:"

    def lesson(item: PackItem, rule: str, reason: str) -> List[str]:
        lines = [f"{head(item)} {rule}".rstrip()]
        if with_reason and reason:
            lines.append(f"  Why: {reason}")
        lines.append(_because(item))
        return lines

    def whole(rules: Sequence[str], reasons: Sequence[str]) -> List[str]:
        lines = [heading, "", intro, ""]
        for item, rule, reason in zip(items, rules, reasons, strict=True):
            lines.extend(lesson(item, rule, reason))
        return lines + ["", closing]

    rules = [" ".join(i.rule.split()) for i in items]
    reasons = [" ".join(i.reason.split()) if with_reason else "" for i in items]
    lines = whole(rules, reasons)
    if len("\n".join(lines)) <= SECTION_LIMIT:
        return lines
    # Too long: share what the skeleton leaves between the lessons' rules and reasons.
    more = " (cut: vault_read the id for the rest)"
    skeleton = len("\n".join(whole([""] * len(items), [""] * len(items))))
    room = SECTION_LIMIT - skeleton - len(items) * (len(more) + len(_CUT) + len("  Why: ") + 2)
    share = max(room // max(len(items), 1), 0)
    cut_rules, cut_reasons = [], []
    for rule, reason in zip(rules, reasons, strict=True):
        reason_room = min(len(reason), share // 3)
        rule_room = share - reason_room
        if len(rule) < rule_room:
            reason_room += rule_room - len(rule)
        cut_rule = rule if len(rule) <= rule_room else _cut(rule, rule_room) + more
        cut_rules.append(cut_rule)
        cut_reasons.append(_cut(reason, reason_room))
    lines = whole(cut_rules, cut_reasons)
    if len("\n".join(lines)) > SECTION_LIMIT:
        # Match lines alone exceed the bound: keep the ids and the match lines, drop the text.
        lines = whole(["(read it with vault_read)"] * len(items), [""] * len(items))
    return lines


def briefing_lines(pack: Pack) -> List[str]:
    """The 'Shown because' section for a build run's briefing, or nothing when the pack holds no
    lesson or its selection failed (FR-4, FR-5, FR-11)."""
    if pack.failed or not pack.lessons:
        return []
    return _render(
        SECTION_HEADING,
        "Lessons from earlier work on this project, chosen because they match this task. A lesson "
        "marked candidate has been challenged and stood, but is not yet promoted.",
        pack.lessons,
        "Where a lesson shaped your work, name its id in your task notes or evidence.",
        with_reason=True,
    )


def review_lines(items: Sequence[PackItem]) -> List[str]:
    """The reviewer's section: the lessons the builder was shown this round, to check they were
    followed (FR-7). Nothing when the builder was shown none."""
    if not items:
        return []
    return _render(
        REVIEW_HEADING,
        "The builder's briefing for this round carried these lessons. Check the work followed them.",
        items,
        "Where a lesson was not followed, name its id in your verdict notes.",
        with_reason=False,
    )


# --- the log (FR-8) -------------------------------------------------------------------------------


def _id() -> str:
    return f"cpush-{uuid.uuid4().hex[:12]}"


async def record(
    db: AsyncSession,
    project_id: str,
    entry_id: Optional[str],
    task_id: str,
    role: str,
    pack: Pack,
    run_id: Optional[str] = None,
) -> None:
    """Stage the log rows for one briefing in *db*'s transaction: a pushed row per lesson shown,
    a skipped row per matching lesson not shown, and, when nothing was shown, one row saying why
    (`none`) or that selection failed (`failed`). Never raises: written under a savepoint, so a
    failure (the table absent after a downgrade, D5) leaves the caller's transaction whole."""
    rows: List[ContextPush] = []

    def row(**fields: Any) -> None:
        rows.append(
            ContextPush(
                id=_id(),
                project_id=project_id,
                entry_id=entry_id,
                run_id=run_id,
                task_id=task_id,
                role=role,
                matched=fields.pop("matched", []),
                **fields,
            )
        )

    if pack.failed:
        row(outcome=FAILED, reason=pack.failed)
    for item in pack.lessons:
        row(
            lesson_id=item.lesson_id,
            outcome=PUSHED,
            rank=item.rank,
            matched=list(item.matched),
            matched_value=item.matched_value,
            shown_again=item.shown_again,
        )
    for skip in pack.skips:
        row(
            lesson_id=skip.lesson_id,
            outcome=SKIPPED,
            matched=list(skip.matched),
            matched_value=skip.matched_value,
            reason=skip.reason,
        )
    if not pack.failed and not pack.lessons:
        row(outcome=NONE, reason=pack.none_reason or NOTHING_MATCHED)
    # The cited facts (FR-7, FR-10): a pushed row per fact listed, or the one failed row.
    if pack.facts_failed:
        row(item_kind=FACT, outcome=FAILED, reason=pack.facts_failed)
    for item in pack.facts:
        row(
            item_kind=FACT,
            fact_id=item.fact_id,
            outcome=PUSHED,
            requirement_ids=list(item.requirement_ids),
            shown_in_full=item.shown_in_full,
            warning_kind=item.warning_kind,
        )
    try:
        async with db.begin_nested():
            db.add_all(rows)
            await db.flush()
    except Exception:  # noqa: BLE001 -- the log is an aid; the briefing still goes out
        logger.warning("context pack log failed for %s", task_id, exc_info=True)


# --- named (FR-9, D3) -----------------------------------------------------------------------------

#: Where a run named a lesson it was pushed.
TASK_NOTES, EVIDENCE, CHECKPOINT_NOTES, VERDICT = (
    "task_notes",
    "evidence",
    "checkpoint_notes",
    "verdict",
)
NAMED = "named"
#: The run a fact was pushed to calling vault_read on it, recorded with `where` `vault_read` (FR-8
#: of `builders-and-reviewers-get-the-facts-their-requirements-cite`).
READ, VAULT_READ = "read", "vault_read"


def _named_in(lesson_id: str, text: str) -> bool:
    """Whether *lesson_id* appears in *text* as a whole id, not inside a longer one."""
    return re.search(rf"(?<![\w-]){re.escape(lesson_id)}(?![\w-])", text) is not None


async def _pushed_to_run(db: AsyncSession, project_id: str, run_id: str) -> List[ContextPush]:
    """The pushed lesson and fact rows of every briefing delivered to *run_id*: those of the queue
    entries it received (D2), and those recorded against the run itself where no entry exists
    (D8)."""
    delivered = select(InboundQueueEntry.id).where(
        InboundQueueEntry.project_id == project_id,
        InboundQueueEntry.delivered_in_run_id == run_id,
    )
    rows = await db.execute(
        select(ContextPush)
        .where(
            ContextPush.project_id == project_id,
            ContextPush.outcome == PUSHED,
            ContextPush.lesson_id.is_not(None) | ContextPush.fact_id.is_not(None),
            (ContextPush.entry_id.in_(delivered))
            | (ContextPush.entry_id.is_(None) & (ContextPush.run_id == run_id)),
        )
        .order_by(ContextPush.sequence)
    )
    return list(rows.scalars().all())


async def note_named(
    db: AsyncSession, project_id: str, run_id: Optional[str], where: str, text: Optional[str]
) -> None:
    """Stage a `named` row in *db*'s transaction for each lesson or cited fact pushed to *run_id*
    whose id appears in *text*, which the run wrote at *where* (D3): one row per push per run per
    place, so naming it again there adds nothing. An id the run was not pushed adds no row. Never
    raises: written under a savepoint, so the write it rides on goes through whatever happens."""
    if not run_id or not text:
        return
    await _note_use(
        db,
        project_id,
        run_id,
        NAMED,
        where,
        lambda push: _named_in(push.lesson_id or push.fact_id or "", text),
    )


async def note_read(
    db: AsyncSession, project_id: str, run_id: Optional[str], entry_id: str
) -> None:
    """Stage a `read` row in *db*'s transaction for each push of the fact *entry_id* to *run_id*:
    the run it was pushed to called vault_read on it (FR-8). Once per push per run; a read by a
    run it was not pushed to adds nothing. Never raises."""
    if not run_id or not entry_id:
        return
    await _note_use(db, project_id, run_id, READ, VAULT_READ, lambda p: p.fact_id == entry_id)


async def _note_use(
    db: AsyncSession,
    project_id: str,
    run_id: str,
    kind: str,
    where: str,
    matches: Callable[[ContextPush], bool],
) -> None:
    try:
        async with db.begin_nested():
            pushes = [p for p in await _pushed_to_run(db, project_id, run_id) if matches(p)]
            if not pushes:
                return
            seen = set(
                (
                    await db.execute(
                        select(ContextPushUse.push_id).where(
                            ContextPushUse.project_id == project_id,
                            ContextPushUse.run_id == run_id,
                            ContextPushUse.kind == kind,
                            ContextPushUse.where == where,
                            ContextPushUse.push_id.in_([p.id for p in pushes]),
                        )
                    )
                )
                .scalars()
                .all()
            )
            db.add_all(
                ContextPushUse(
                    id=f"cpuse-{uuid.uuid4().hex[:12]}",
                    project_id=project_id,
                    push_id=push.id,
                    run_id=run_id,
                    kind=kind,
                    where=where,
                )
                for push in pushes
                if push.id not in seen
            )
            await db.flush()
    except Exception:  # noqa: BLE001 -- counting is an aid; the agent's write still goes through
        logger.warning("context pack %s log failed for run %s", kind, run_id, exc_info=True)


# --- credit on approval (D9) ----------------------------------------------------------------------

#: The places a build run's naming counts toward promotion; a reviewer's `verdict` never does.
CREDITED = (TASK_NOTES, EVIDENCE, CHECKPOINT_NOTES)


async def _named_by_builds(db: AsyncSession, project_id: str, task_id: str) -> Dict[str, str]:
    """The lessons a build run of *task_id* was pushed and named in its task notes, evidence or
    checkpoint notes, each with the first run that named it."""
    rows = await db.execute(
        select(ContextPush.lesson_id, ContextPushUse.run_id)
        .join(ContextPushUse, ContextPushUse.push_id == ContextPush.id)
        .where(
            ContextPush.project_id == project_id,
            ContextPush.task_id == task_id,
            ContextPush.role == BUILD,
            ContextPush.outcome == PUSHED,
            ContextPush.lesson_id.is_not(None),
            ContextPushUse.project_id == project_id,
            ContextPushUse.kind == NAMED,
            ContextPushUse.where.in_(CREDITED),
        )
        .order_by(ContextPushUse.sequence)
    )
    named: Dict[str, str] = {}
    for lesson_id, run_id in rows.all():
        named.setdefault(lesson_id, run_id)
    return named


async def credit_on_approval(
    db: AsyncSession, project_id: str, project_root: Path, private_root: Path, task: Task
) -> List[str]:
    """Credit each lesson a build run of *task*, just approved, was pushed and named: one `helped`
    entry `{build, task, run, at}` per lesson per task, `build` being the task's build or
    `task:<id>` for a task in none, then evaluate its promotion (D9). A task sent back and approved
    again is credited once. Answers the lessons credited this time."""
    named = await _named_by_builds(db, project_id, task.id)
    build = task.build_id or f"task:{task.id}"
    credited: List[str] = []
    for lesson_id, run_id in named.items():
        entry = {"build": build, "task": task.id, "run": run_id, "at": lessons._now()}

        def add(current: Dict[str, Any], entry: Dict[str, Any] = entry) -> Dict[str, Any]:
            helped = list(current.get("helped") or [])
            if any(h.get("task") == entry["task"] for h in helped):
                return current
            return {**current, "helped": [*helped, entry]}

        try:
            await asyncio.to_thread(vault.update_lesson, project_root, private_root, lesson_id, add)
        except vault.VaultError:
            logger.warning("lesson %s named by %s is gone; not credited", lesson_id, task.id)
            continue
        await lessons.evaluate_promotion(db, project_id, project_root, private_root, lesson_id)
        credited.append(lesson_id)
    return credited


async def credit_after_approval(db: AsyncSession, task: Task) -> None:
    """The approval path's hook for `credit_on_approval`: nothing to do when no build run of the
    task named a lesson, and never raises, so a failure here neither refuses nor rolls back the
    approval it rides on (D9)."""
    try:
        # Under a savepoint, so a database error here leaves the approval's transaction usable.
        async with db.begin_nested():
            if not await _named_by_builds(db, task.project_id, task.id):
                return
            root, private = await _roots(db, task.project_id)
            await credit_on_approval(db, task.project_id, root, private, task)
    except Exception:  # noqa: BLE001 -- crediting is an aid; the approval stands
        logger.warning("crediting named lessons failed for %s", task.id, exc_info=True)
