"""Lesson items: their storage and every change to their state
(`lessons-are-items-with-a-trigger-scope-and-life-cycle`, D1, D2, D8).

A lesson is a vault source of type `lesson` whose meta carries a `lesson` block (`vault.check_lesson`
is its shape). This module owns that block: it writes candidates and makes every state change,
always as Hub code and never as a model's output (D2). The jobs that derive and challenge lessons
call it; it asks no model anything.

The life cycle:

    candidate --challenge stand--> candidate --repeat in a 2nd build | failed check, then approval--> promoted
    candidate --challenge reject--> rejected
    promoted  --challenge reject | anchor gone | operator--> retired

`evaluate_promotion` runs after each challenge and each repeat. A candidate the challenger let
stand is promoted exactly when it has repeated in at least two distinct builds, or it cites a
failed check run on the task it came from and that task has since been approved (FR-7, D8).
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import vault
from .db.models import TaskCheckRun, TaskTransition

CANDIDATE, PROMOTED, REJECTED, RETIRED = vault.LESSON_STATES
VERDICTS = ("reject", "stand")
#: Who closed a lesson (`closed.by`).
CLOSERS = ("challenger", "operator", "revalidation")
#: The longest name a lesson's entry takes from its rule.
_NAME_CHARS = 120


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _today() -> str:
    return date.today().isoformat()


def _name(rule: str) -> str:
    line = " ".join(rule.split())
    return line if len(line) <= _NAME_CHARS else line[: _NAME_CHARS - 1].rstrip() + "…"


def _body(rule: str, reason: str, example: Optional[str]) -> str:
    """The lesson's text, which lexical search reads: its rule, why, and the example."""
    body = f"{rule.strip()}\n\nWhy: {reason.strip()}\n"
    if example and example.strip():
        body += f"\nExample:\n\n{example.strip()}\n"
    return body


def write_candidate(
    project_root: Path,
    private_root: Path,
    *,
    rule: str,
    reason: str,
    cites: Iterable[str],
    origin: Dict[str, Any],
    paths: Iterable[str] = (),
    capability: Optional[str] = None,
    reason_classes: Iterable[str] = (),
    example: Optional[str] = None,
    made_by: Dict[str, Any],
) -> Dict[str, Any]:
    """Write one `candidate` lesson and answer it as `{id, name, lesson}`. Refused
    (`vault.VaultError`) with no trigger, no rule or reason, or no citation, before anything is
    written. The origin build, when there is one, counts as its first build. *made_by* names the
    job that wrote it, as `{"job": ...}`."""
    block: Dict[str, Any] = {
        "state": CANDIDATE,
        "trigger": {
            "paths": list(paths),
            "capability": capability,
            "reason_classes": list(reason_classes),
        },
        "rule": rule,
        "reason": reason,
        "example": example,
        "cites": list(cites),
        "origin": dict(origin),
        "repeats": [],
        "helped": [],
        "challenge": None,
        "closed": None,
        "last_validated": _today(),
    }
    block = vault.check_lesson(block)
    entry = vault.add_source(
        project_root,
        private_root,
        name=_name(block["rule"]),
        type=vault.LESSON,
        content=_body(block["rule"], block["reason"], block["example"]),
        visibility="tracked",
        made_by=made_by,
        lesson=block,
    )
    build = block["origin"].get("build")
    if build:
        block = vault.update_lesson(
            project_root,
            private_root,
            entry["id"],
            lambda b: {**b, "repeats": [{"build": build, "entry": entry["id"], "at": _now()}]},
        )
    return {"id": entry["id"], "name": entry["name"], "lesson": block}


def read(project_root: Path, private_root: Path, lesson_id: str) -> Dict[str, Any]:
    """A lesson's block, or `VaultError` 404."""
    found = vault.source_text(project_root, private_root, lesson_id)
    if found is None or vault.lesson_state(found[0]) is None:
        raise vault.VaultError(f"No lesson '{lesson_id}'", status=404)
    return found[0]["lesson"]


def builds(block: Dict[str, Any]) -> List[str]:
    """The distinct builds a lesson has been recorded in, first first."""
    seen: List[str] = []
    for repeat in block.get("repeats") or []:
        if repeat.get("build") and repeat["build"] not in seen:
            seen.append(repeat["build"])
    return seen


def helped_builds(block: Dict[str, Any]) -> List[str]:
    """The distinct builds in which a build run named the lesson in work later approved, first
    first (`each-task-s-briefing-carries-the-few-items-that-matter`, D9)."""
    seen: List[str] = []
    for helped in block.get("helped") or []:
        if helped.get("build") and helped["build"] not in seen:
            seen.append(helped["build"])
    return seen


def promotion_due(block: Dict[str, Any], *, check_backed: bool) -> bool:
    """Whether a lesson is to be promoted now: a candidate the challenger let stand that has
    repeated in two distinct builds, or is backed by a failed check later approved (FR-7), or was
    named by build runs of approved work in two distinct builds (D9)."""
    if block["state"] != CANDIDATE:
        return False
    challenge = block.get("challenge") or {}
    if challenge.get("verdict") != "stand":
        return False
    return len(builds(block)) >= 2 or check_backed or len(helped_builds(block)) >= 2


async def check_backed(db: AsyncSession, project_id: str, block: Dict[str, Any]) -> bool:
    """Whether *block* cites a `chk-` run with state `failed` on the task it came from, and that
    task was approved after the run started (D8). Decided from the records, by no model."""
    task_id = (block.get("origin") or {}).get("task")
    cited = [c for c in block.get("cites") or [] if c.startswith("chk-")]
    if not task_id or not cited:
        return False
    failed = (
        await db.execute(
            select(TaskCheckRun.started_at).where(
                TaskCheckRun.project_id == project_id,
                TaskCheckRun.task_id == task_id,
                TaskCheckRun.id.in_(cited),
                TaskCheckRun.state == "failed",
            )
        )
    ).scalars()
    earliest = min(failed, default=None)
    if earliest is None:
        return False
    approved = await db.scalar(
        select(TaskTransition.id)
        .where(
            TaskTransition.project_id == project_id,
            TaskTransition.task_id == task_id,
            TaskTransition.to_status == "approved",
            TaskTransition.created_at >= earliest,
        )
        .limit(1)
    )
    return approved is not None


async def evaluate_promotion(
    db: AsyncSession, project_id: str, project_root: Path, private_root: Path, lesson_id: str
) -> Dict[str, Any]:
    """Promote the lesson when its evidence is now enough (FR-7), and answer its block. Run after
    each challenge and each repeat; a lesson that is not due is answered unchanged."""
    block = await asyncio.to_thread(read, project_root, private_root, lesson_id)
    if block["state"] != CANDIDATE:
        return block
    backed = await check_backed(db, project_id, block)

    def promote(current: Dict[str, Any]) -> Dict[str, Any]:
        # Decided again on the block as it is under the write lock, against a concurrent change.
        if promotion_due(current, check_backed=backed):
            return {**current, "state": PROMOTED, "last_validated": _today()}
        return current

    return await asyncio.to_thread(
        vault.update_lesson, project_root, private_root, lesson_id, promote
    )


def _closed(by: str, reason: str) -> Dict[str, Any]:
    if by not in CLOSERS:
        raise ValueError(f"closed by one of {', '.join(CLOSERS)}, not {by!r}")
    if not reason or not reason.strip():
        raise vault.VaultError("Closing a lesson needs a reason.")
    return {"by": by, "at": _now(), "reason": reason.strip()}


async def record_challenge(
    db: AsyncSession,
    project_id: str,
    project_root: Path,
    private_root: Path,
    lesson_id: str,
    *,
    verdict: str,
    reason: str,
    model: str,
) -> Dict[str, Any]:
    """Record the challenger's verdict on a lesson and answer its block. `reject` makes a
    candidate `rejected` and a promoted lesson `retired`, with the reason; `stand` changes no
    state by itself, and the promotion rule then decides (D2). Any other verdict, a promotion
    among them, is refused: the challenger never promotes (FR-5). 409 for a lesson already
    rejected or retired."""
    if verdict not in VERDICTS:
        raise vault.VaultError(f"A challenge's verdict is reject or stand, not {verdict!r}.")
    if not reason or not reason.strip():
        raise vault.VaultError("A challenge needs a reason.")
    challenge = {"verdict": verdict, "reason": reason.strip(), "model": model, "at": _now()}

    def record(current: Dict[str, Any]) -> Dict[str, Any]:
        if current["state"] not in (CANDIDATE, PROMOTED):
            raise vault.VaultError(f"This lesson is already {current['state']}.", status=409)
        changed = {**current, "challenge": challenge}
        if verdict == "reject":
            changed["state"] = REJECTED if current["state"] == CANDIDATE else RETIRED
            changed["closed"] = _closed("challenger", reason)
        return changed

    after = await asyncio.to_thread(
        vault.update_lesson, project_root, private_root, lesson_id, record
    )
    if after["state"] == RETIRED:
        # A retired lesson leaves the vault index with its pin or hold
        # (`every-turn-carries-a-small-vault-index`, FR-18).
        from . import vault_pins

        await vault_pins.release(db, project_id, [lesson_id])
    return await evaluate_promotion(db, project_id, project_root, private_root, lesson_id)


async def record_repeat(
    db: AsyncSession,
    project_id: str,
    project_root: Path,
    private_root: Path,
    lesson_id: str,
    *,
    build: str,
    entry: str,
    cites: Iterable[str] = (),
    reason: Optional[str] = None,
    paths: Iterable[str] = (),
) -> Dict[str, Any]:
    """Record that the lesson repeated in *build*, as the candidate *entry* the challenger judged a
    repeat of it (FR-8), and answer its block. *cites* and *reason* are the challenger's: the two
    entries it judged the same, and why. *paths* are the candidate's trigger paths: the same mistake
    made in another file widens the lesson's trigger to that file, so it applies where it recurred.
    A build already recorded is not counted twice. 409 for a lesson that is rejected or retired."""
    if not build:
        raise vault.VaultError("A repeat names the build it came from.")
    repeat: Dict[str, Any] = {"build": build, "entry": entry, "at": _now()}
    if cites:
        repeat["cites"] = list(cites)
    if reason and reason.strip():
        repeat["reason"] = reason.strip()

    def record(current: Dict[str, Any]) -> Dict[str, Any]:
        if current["state"] not in (CANDIDATE, PROMOTED):
            raise vault.VaultError(f"This lesson is already {current['state']}.", status=409)
        trigger = dict(current.get("trigger") or {})
        known = list(trigger.get("paths") or [])
        wider = known + [path for path in dict.fromkeys(paths) if path and path not in known]
        if wider != known:
            current = {**current, "trigger": {**trigger, "paths": wider}}
        if build in builds(current):
            return current
        repeats = list(current.get("repeats") or [])
        repeats.append(repeat)
        return {**current, "repeats": repeats}

    await asyncio.to_thread(vault.update_lesson, project_root, private_root, lesson_id, record)
    return await evaluate_promotion(db, project_id, project_root, private_root, lesson_id)


def record_repeat_of(
    project_root: Path,
    private_root: Path,
    lesson_id: str,
    *,
    existing: str,
    reason: str,
    model: str,
) -> Dict[str, Any]:
    """Record on a candidate the challenger's verdict that it repeats lesson *existing* (FR-8): a
    `stand` naming the lesson it repeats, with no state change and no promotion, since the repeat
    is counted on *existing* and this candidate is then archived rather than kept as a second
    lesson. Answers its block; 409 for a lesson that is not a candidate."""
    if not reason or not reason.strip():
        raise vault.VaultError("A challenge needs a reason.")
    challenge = {
        "verdict": "stand",
        "reason": reason.strip(),
        "model": model,
        "at": _now(),
        "repeats": existing,
    }

    def record(current: Dict[str, Any]) -> Dict[str, Any]:
        if current["state"] != CANDIDATE:
            raise vault.VaultError(f"This lesson is already {current['state']}.", status=409)
        return {**current, "challenge": challenge}

    return vault.update_lesson(project_root, private_root, lesson_id, record)


def retire(
    project_root: Path, private_root: Path, lesson_id: str, *, by: str, reason: str
) -> Dict[str, Any]:
    """Retire a lesson with who retired it, when and why, and answer its block. It stays readable.
    409 for one already retired."""
    closed = _closed(by, reason)

    def record(current: Dict[str, Any]) -> Dict[str, Any]:
        if current["state"] == RETIRED:
            raise vault.VaultError("This lesson is already retired.", status=409)
        return {**current, "state": RETIRED, "closed": closed}

    return vault.update_lesson(project_root, private_root, lesson_id, record)


def revalidate(
    project_root: Path,
    private_root: Path,
    lesson_id: str,
    *,
    gone: Optional[str] = None,
    today: Optional[str] = None,
) -> Dict[str, Any]:
    """The outcome of re-checking a lesson's anchors (FR-9): *gone* says what is missing (every
    cited path, or the capability), and retires it with that reason; None sets its last-validated
    day to *today*. Answers its block."""
    if gone:
        return retire(project_root, private_root, lesson_id, by="revalidation", reason=gone)
    day = today or _today()
    vault.check_dated(day)
    return vault.update_lesson(
        project_root, private_root, lesson_id, lambda b: {**b, "last_validated": day}
    )
