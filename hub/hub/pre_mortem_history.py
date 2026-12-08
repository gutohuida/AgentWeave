"""The project's own history a pre-mortem pass is given: matching lessons, and for the build pass the
work or spec send-backs on other documents' tasks that touched the same files or capabilities.

`the-pre-mortem-is-grounded-in-this-project-s-past-failures` (FR-2, FR-3, FR-4). Deterministic and
read-only, like the briefing's context pack, whose matcher it reuses (`context_pack.matching_lessons`
and `path_matches`): no model, no write.

- **Lessons.** The requirements pass is given the eligible lessons whose trigger capability is one the
  document names (tasks do not exist yet, so only capability can match); the build pass those whose
  trigger matches one of its tasks' files or a capability it names. At most `LESSON_CAP`, ranked as
  the context pack ranks them.
- **Send-backs** (build pass only). Moves to `revision_needed` whose current fault side (the latest
  `SendBackFault` row) is `work` or `spec`, on tasks of *other* documents, newest first, at most
  `SEND_BACK_CAP`. One matches when one of its task's files matches one of this document's task
  files, or when its document names a capability this one names. A past task's files are its
  declared files; where it declares none (`[]` means unknown), the files its merged integrations
  changed, read from git read-only. A commit that is no longer readable contributes nothing.

`given_ids` is what a `from_history` finding may cite for the Hub to keep its mark (FR-4).
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import context_pack, project_workspace, spec_documents, vault
from .db.models import SendBackFault, SpecDocument, Task, TaskIntegration, TaskTransition

logger = logging.getLogger(__name__)

#: The most lessons a pass is given, and the most send-backs the build pass is (proposed, not
#: measured: the document's evidence limits).
LESSON_CAP = 5
SEND_BACK_CAP = 10
#: The fault sides that say something about the work or the spec; harness, merge and paperwork
#: faults are not history.
HISTORY_SIDES = ("work", "spec")
DECLARED, LANDED = "declared", "landed"


def capabilities_of(payload: Optional[Dict[str, Any]]) -> List[str]:
    """The capabilities a document's payload names under `capabilities.changes`."""
    link = (payload or {}).get("capabilities")
    changes = link.get("changes") if isinstance(link, dict) else None
    return [c for c in changes or [] if isinstance(c, str) and c.strip()]


def task_files(payload: Optional[Dict[str, Any]]) -> List[str]:
    """Every file the document's tasks declare, once each, in the order declared."""
    files: List[str] = []
    for task in (payload or {}).get("tasks") or []:
        if isinstance(task, dict):
            files.extend(str(p).strip() for p in task.get("files") or [] if str(p).strip())
    return list(dict.fromkeys(files))


def lessons_for(
    kept: Sequence[Dict[str, Any]], files: Sequence[str], capabilities: Sequence[str]
) -> List[Dict[str, Any]]:
    """The eligible lessons matching *files* or *capabilities*, ranked, at most `LESSON_CAP`."""
    eligible, _ = context_pack.matching_lessons(kept, files, capabilities)
    return [
        {
            "id": entry["id"],
            "rule": entry["lesson"].get("rule") or "",
            "reason": entry["lesson"].get("reason") or "",
            "matched": dimensions,
            "matched_value": "; ".join(values),
        }
        for entry, dimensions, values in eligible[:LESSON_CAP]
    ]


def _changed_files(root: Path, sha: str) -> Optional[List[str]]:
    """The files *sha* changed against its first parent, or None when git cannot read it here."""
    from .requirement_evidence import _git

    out = _git(root, "diff", "--name-only", f"{sha}^1", sha)
    if out is None:
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


async def _landed_files(db: AsyncSession, project_id: str, task_id: str, root: Path) -> List[str]:
    """The files the task's merged integrations changed on the main branch; an unreadable commit
    contributes nothing."""
    rows = (
        await db.execute(
            select(TaskIntegration.merged_sha, TaskIntegration.commit_sha).where(
                TaskIntegration.project_id == project_id,
                TaskIntegration.task_id == task_id,
                TaskIntegration.outcome == "merged",
            )
        )
    ).all()
    files: List[str] = []
    for merged_sha, commit_sha in rows:
        sha = merged_sha or commit_sha
        if not sha:
            continue
        try:
            changed = await asyncio.to_thread(_changed_files, root, sha)
        except Exception:  # noqa: BLE001 -- history is an aid; the firing goes on without it
            logger.warning("could not read the files of %s", sha, exc_info=True)
            changed = None
        files.extend(changed or [])
    return list(dict.fromkeys(files))


def _path_hit(mine: Sequence[str], theirs: Sequence[str]) -> Optional[str]:
    """This document's task file that one of *theirs* matches, or None."""
    return next(
        (m for m in mine for t in theirs if context_pack.path_matches(m, t)),
        None,
    )


async def send_backs_for(
    db: AsyncSession,
    project_id: str,
    document_id: str,
    files: Sequence[str],
    capabilities: Sequence[str],
    workspace: Any,
) -> List[Dict[str, Any]]:
    """The work or spec send-backs on other documents' tasks matching *files* or *capabilities*,
    newest first, at most `SEND_BACK_CAP` (FR-3)."""
    if not files and not capabilities:
        return []
    rows = (
        await db.execute(
            select(TaskTransition, Task)
            .join(Task, Task.id == TaskTransition.task_id)
            .where(
                TaskTransition.project_id == project_id,
                TaskTransition.to_status == "revision_needed",
                Task.spec_document_id.is_not(None),
                Task.spec_document_id != document_id,
            )
            .order_by(TaskTransition.sequence.desc())
        )
    ).all()
    if not rows:
        return []
    sides: Dict[str, str] = {}
    for transition_id, side in (
        await db.execute(
            select(SendBackFault.transition_id, SendBackFault.side)
            .where(
                SendBackFault.project_id == project_id,
                SendBackFault.transition_id.in_([t.id for t, _ in rows]),
            )
            .order_by(SendBackFault.sequence)
        )
    ).all():
        sides[transition_id] = side
    wanted = {context_pack._capability_key(c) for c in capabilities}
    root = Path(workspace.root)
    files_of: Dict[str, Tuple[List[str], str]] = {}
    capabilities_by_document: Dict[str, List[str]] = {}
    found: List[Dict[str, Any]] = []
    for transition, task in rows:
        if len(found) >= SEND_BACK_CAP:
            break
        side = sides.get(transition.id)
        if side not in HISTORY_SIDES:
            continue
        if task.id not in files_of:
            declared = [p for p in task.declared_files or [] if isinstance(p, str) and p.strip()]
            if declared:
                files_of[task.id] = (declared, DECLARED)
            else:
                files_of[task.id] = (
                    await _landed_files(db, project_id, task.id, root),
                    LANDED,
                )
        theirs, source = files_of[task.id]
        matched: Optional[str] = None
        value: Optional[str] = None
        hit = _path_hit(files, theirs)
        if hit is not None:
            matched, value = context_pack.PATH, hit
        elif wanted:
            document_key = task.spec_document_id or ""
            if document_key not in capabilities_by_document:
                capabilities_by_document[document_key] = await _document_capabilities(
                    db, document_key, workspace
                )
            shared = next(
                (
                    c
                    for c in capabilities_by_document[document_key]
                    if context_pack._capability_key(c) in wanted
                ),
                None,
            )
            if shared is not None:
                matched, value = context_pack.CAPABILITY, shared
        if matched is None:
            continue
        found.append(
            {
                "transition": transition.id,
                "task": task.readable_id or task.id,
                "title": task.title,
                "reason_class": transition.reason_class,
                "side": side,
                "reason": transition.reason or "",
                "matched": matched,
                "matched_value": value,
                "files_source": source,
                "at": transition.created_at.isoformat() if transition.created_at else None,
            }
        )
    return found


async def _document_capabilities(db: AsyncSession, document_id: str, workspace: Any) -> List[str]:
    document = await db.get(SpecDocument, document_id)
    if document is None:
        return []
    try:
        payload = await asyncio.to_thread(spec_documents.read_payload, workspace, document.path)
    except Exception:  # noqa: BLE001 -- an unreadable document names no capability
        logger.warning("could not read %s for its capabilities", document.path, exc_info=True)
        return []
    return capabilities_of(payload)


async def assemble(
    db: AsyncSession,
    project_id: str,
    document_id: str,
    payload: Dict[str, Any],
    build: bool,
) -> Dict[str, Any]:
    """The history one pass is given: `lessons`, and for the build pass `send_backs` too. A part
    that cannot be read is left empty, so the firing goes on without it."""
    capabilities = capabilities_of(payload)
    files = task_files(payload) if build else []
    history: Dict[str, Any] = {"lessons": []}
    try:
        workspace = await project_workspace.resolve_project_workspace(db, project_id)
        settings = await vault.get_settings(db, project_id)
        private = Path(settings["effective_private_location"])
        kept = await asyncio.to_thread(vault.list_lessons, workspace.root, private)
        history["lessons"] = lessons_for(kept, files, capabilities)
    except Exception:  # noqa: BLE001 -- history is an aid
        logger.warning("pre-mortem lessons could not be read for %s", document_id, exc_info=True)
        workspace = None
    if build:
        history["send_backs"] = []
        try:
            if workspace is None:
                workspace = await project_workspace.resolve_project_workspace(db, project_id)
            history["send_backs"] = await send_backs_for(
                db, project_id, document_id, files, capabilities, workspace
            )
        except Exception:  # noqa: BLE001 -- history is an aid
            logger.warning(
                "pre-mortem send-backs could not be read for %s", document_id, exc_info=True
            )
    return history


def given_ids(history: Optional[Dict[str, Any]]) -> Set[str]:
    """The lesson ids and transition ids a firing was given: what a `from_history` finding must
    cite one of to keep its mark (FR-4)."""
    history = history or {}
    ids = {item["id"] for item in history.get("lessons") or []}
    ids.update(item["transition"] for item in history.get("send_backs") or [])
    return ids
