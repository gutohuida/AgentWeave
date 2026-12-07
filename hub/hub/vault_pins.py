"""The vault index's size, the operator's pinned lessons and the lessons kept out of it
(`every-turn-carries-a-small-vault-index`, task `pins-and-size`; the design's Contract).

Every turn carries a small index of promoted lessons: the operator's pins first, in pin order, then
the other promoted lessons by a use score that decays with age, at most as many as the project's
index size holds (Small 3, Medium 7, Large 16). A lesson the operator keeps out is listed in no
turn's index and stays promoted everywhere else. Only the operator pins, unpins, keeps out, lets
back in and chooses the size: the routes sit on the operator credential (`api/v1/vault.py`) and no
agent tool reaches this module.

`index` is the one selection: the index route answers it, and the turn renderer reads the same, so
the view shows what the next turn carries (algorithm 'index selection'). It is computed on each
request from the lessons' files, the pins and the holds. A pin or hold whose lesson is no longer
promoted, or is archived, is deleted there as well as where the Hub retires or archives a lesson
(`release`), so a path that changes a lesson's state without a session still frees its place.

A refusal is `IndexRefused`, carrying the Contract's HTTP status and code.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import vault
from .db.models import VaultIndexHold, VaultIndexPin, VaultSettings

#: The index sizes and how many lessons each holds, smallest first (FR-13).
SIZES: Tuple[Tuple[str, str, int], ...] = (
    ("small", "Small", 3),
    ("medium", "Medium", 7),
    ("large", "Large", 16),
)
CAPACITY: Dict[str, int] = {size: lessons for size, _label, lessons in SIZES}
LABEL: Dict[str, str] = {size: label for size, label, _lessons in SIZES}
DEFAULT_SIZE = "medium"

#: The line every turn's section ends with, shared by the renderer and the view (Contract).
TOOL_LINE = vault.TOOL_LINE

#: Older use counts half every this many days (algorithm 'lesson use score').
HALF_LIFE_DAYS = 30.0

#: At most this many of a lesson's paths are named in its line; the rest are counted.
_PATHS_NAMED = 3

HELD_OUT_MESSAGE = "this lesson is kept out of the index; let it back in first."
PINNED_MESSAGE = "this lesson is pinned; unpin it first."


class IndexRefused(Exception):  # noqa: N818 - "refused" is the outcome, not a fault
    """A change to the index the Hub will not make; nothing was saved. Routes answer it as
    `{"detail": {"code", "message", ...}}` with `status`."""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    @property
    def detail(self) -> Dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.extra}


def size_choices() -> List[Dict[str, Any]]:
    """The three sizes as the setting offers them, each with how many lessons it holds."""
    return [{"size": size, "label": label, "lessons": n} for size, label, n in SIZES]


# --------------------------------------------------------------------------- the lesson line


def _either(items: Sequence[str]) -> str:
    """'A', 'A or B', 'A, B or C'."""
    if len(items) == 1:
        return items[0]
    return f"{', '.join(items[:-1])} or {items[-1]}"


def _parts(parts: Sequence[str]) -> str:
    """One part alone, two as 'A, or B', three as 'A, B, or C'."""
    if len(parts) == 1:
        return parts[0]
    return f"{', '.join(parts[:-1])}, or {parts[-1]}"


def lesson_line(block: Dict[str, Any]) -> str:
    """The lesson's index line without its entry id (algorithm 'lesson line', FR-7): when it
    applies, from its trigger's paths, capability and reason classes in that order, then its rule.
    A turn carries it as `- {line} ({entry_id})`."""
    trigger = block.get("trigger") or {}
    parts: List[str] = []
    paths = [p for p in trigger.get("paths") or [] if p]
    if paths:
        named = paths[:_PATHS_NAMED]
        more = len(paths) - len(named)
        parts.append("editing " + _either(named + ([f"{more} more"] if more else [])))
    capability = trigger.get("capability")
    if capability:
        parts.append(f"working on {capability}")
    classes = [c for c in trigger.get("reason_classes") or [] if c]
    if classes:
        article = "an" if classes[0][:1].lower() in "aeiou" else "a"
        parts.append(f"after {article} " + _either([f"'{c}'" for c in classes]) + " send-back")
    rule = " ".join(str(block.get("rule") or "").split())
    if not parts:
        return rule
    when = _parts(parts)
    # 'After a ... send-back' when the reason class comes first; else 'When editing / working on'.
    when = "A" + when[1:] if when.startswith("after") else "When " + when
    return f"{when}: {rule}"


def turn_line(line: str, entry_id: str) -> str:
    """A lesson's line as a turn carries it."""
    return f"- {line} ({entry_id})"


# --------------------------------------------------------------------------- the use score


def _parse(at: Any) -> Optional[datetime]:
    if not isinstance(at, str) or not at:
        return None
    try:
        when = datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def _latest_by_build(entries: Any) -> Dict[str, datetime]:
    latest: Dict[str, datetime] = {}
    for entry in entries or []:
        if not isinstance(entry, dict) or not entry.get("build"):
            continue
        when = _parse(entry.get("at"))
        if when is None:
            continue
        build = entry["build"]
        if build not in latest or when > latest[build]:
            latest[build] = when
    return latest


def use_score(block: Dict[str, Any], now: Optional[datetime] = None) -> float:
    """The lesson's use score (algorithm 'lesson use score', FR-6): for each distinct build in its
    `helped` entries and each distinct build in its `repeats`, 0.5 ** (days since ÷ 30), summed.
    Reads and shows never count."""
    now = now or datetime.now(timezone.utc)
    score = 0.0
    for entries in (block.get("helped"), block.get("repeats")):
        for when in _latest_by_build(entries).values():
            days = max((now - when).total_seconds() / 86400.0, 0.0)
            score += 0.5 ** (days / HALF_LIFE_DAYS)
    return score


# --------------------------------------------------------------------------- the stored choices


async def get_size(db: AsyncSession, project_id: str) -> str:
    row = await db.get(VaultSettings, project_id)
    size = row.index_size if row is not None else None
    return size if size in CAPACITY else DEFAULT_SIZE


async def pin_ids(db: AsyncSession, project_id: str) -> List[str]:
    """The pinned lessons' ids, in pin order, earliest first."""
    rows = await db.execute(
        select(VaultIndexPin.entry_id)
        .where(VaultIndexPin.project_id == project_id)
        .order_by(VaultIndexPin.position, VaultIndexPin.pinned_at)
    )
    return list(rows.scalars())


async def hold_ids(db: AsyncSession, project_id: str) -> List[str]:
    rows = await db.execute(
        select(VaultIndexHold.entry_id).where(VaultIndexHold.project_id == project_id)
    )
    return list(rows.scalars())


async def release(db: AsyncSession, project_id: str, entry_ids: Sequence[str]) -> None:
    """Delete the pins and holds of lessons retired or archived (FR-18); not committed here."""
    ids = [i for i in entry_ids if i]
    if not ids:
        return
    await db.execute(
        delete(VaultIndexPin).where(
            VaultIndexPin.project_id == project_id, VaultIndexPin.entry_id.in_(ids)
        )
    )
    await db.execute(
        delete(VaultIndexHold).where(
            VaultIndexHold.project_id == project_id, VaultIndexHold.entry_id.in_(ids)
        )
    )
    await db.flush()


# --------------------------------------------------------------------------- the selection


@dataclass(frozen=True)
class _Lesson:
    entry_id: str
    block: Dict[str, Any]
    archived: bool
    created_at: str

    @property
    def promoted(self) -> bool:
        return not self.archived and self.block.get("state") == "promoted"


def lessons_by_id(listed: Sequence[Dict[str, Any]]) -> Dict[str, _Lesson]:
    """*listed* (as `vault.list_lessons` answers) keyed by id, as `select_index` takes them."""
    return {
        one["id"]: _Lesson(one["id"], one["lesson"], bool(one["archived"]), one["created_at"] or "")
        for one in listed
    }


def _lessons(project_root: Path, private_root: Path) -> Dict[str, _Lesson]:
    return lessons_by_id(vault.list_lessons(project_root, private_root))


def select_index(
    lessons: Dict[str, _Lesson],
    pins: Sequence[str],
    holds: Sequence[str],
    size: str,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """The index as the next turn carries it (algorithm 'index selection'): the Contract's body
    `{size, capacity, pinned, ranked, did_not_fit, held_out, room}`. Pins and holds whose lesson
    is not promoted are left out (and are the caller's to delete)."""
    capacity = CAPACITY[size]
    pinned = [lessons[i] for i in pins if i in lessons and lessons[i].promoted]
    pinned_ids = {one.entry_id for one in pinned}
    held_ids = {i for i in holds if i in lessons and lessons[i].promoted} - pinned_ids
    scored = [
        (use_score(one.block, now), one)
        for one in lessons.values()
        if one.promoted and one.entry_id not in pinned_ids
    ]
    # Highest score first; on an equal score the most recently promoted first, which the block
    # records as the day it was last validated (set on promotion), then the newest lesson.
    scored.sort(
        key=lambda pair: (
            pair[0],
            str(pair[1].block.get("last_validated") or ""),
            pair[1].created_at,
        ),
        reverse=True,
    )

    def shaped(one: _Lesson, score: Optional[float] = None) -> Dict[str, Any]:
        item: Dict[str, Any] = {"entry_id": one.entry_id, "line": lesson_line(one.block)}
        if score is not None:
            item["score"] = round(score, 1)
        return item

    eligible = [(s, one) for s, one in scored if one.entry_id not in held_ids]
    room_for_ranked = max(capacity - len(pinned), 0)
    return {
        "size": size,
        "capacity": capacity,
        "pinned": [shaped(one) for one in pinned],
        "ranked": [shaped(one, s) for s, one in eligible[:room_for_ranked]],
        "did_not_fit": [shaped(one, s) for s, one in eligible[room_for_ranked:]],
        "held_out": [shaped(one, s) for s, one in scored if one.entry_id in held_ids],
        "room": max(capacity - len(pinned), 0),
    }


async def _state(
    db: AsyncSession, project_id: str, project_root: Path, private_root: Path
) -> Tuple[Dict[str, _Lesson], List[str], List[str], str]:
    """The lessons, pins, holds and size, after deleting the pins and holds whose lesson is no
    longer promoted or is gone (FR-18)."""
    found = await asyncio.to_thread(_lessons, project_root, private_root)
    pins = await pin_ids(db, project_id)
    holds = await hold_ids(db, project_id)
    stale = [i for i in {*pins, *holds} if i not in found or not found[i].promoted]
    if stale:
        await release(db, project_id, stale)
        pins = [i for i in pins if i not in stale]
        holds = [i for i in holds if i not in stale]
    return found, pins, holds, await get_size(db, project_id)


async def index(
    db: AsyncSession,
    project_id: str,
    project_root: Path,
    private_root: Path,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """The index route's body: what the next turn's index carries, and what it leaves out."""
    lessons, pins, holds, size = await _state(db, project_id, project_root, private_root)
    return select_index(lessons, pins, holds, size, now)


# --------------------------------------------------------------------------- the operator's changes


async def _promoted_lesson(
    project_root: Path, private_root: Path, lessons: Dict[str, _Lesson], entry_id: str, doing: str
) -> _Lesson:
    """The promoted lesson *entry_id*, or the refusal naming why it is not one (FR-19)."""
    one = lessons.get(entry_id)
    if one is None:
        entry = await asyncio.to_thread(vault.read_entry, project_root, private_root, entry_id, 0)
        if entry is None:
            raise IndexRefused(404, "no_entry", f"No vault entry '{entry_id}'.")
        kind = "a fact" if entry.get("kind") == "fact" else f"a {entry.get('type') or 'source'}"
        raise IndexRefused(
            422,
            "not_a_lesson",
            f"Only a promoted lesson can be {doing}; {entry_id} is {kind}, not a lesson.",
        )
    if one.archived:
        raise IndexRefused(
            422,
            "not_promoted",
            f"Only a promoted lesson can be {doing}; {entry_id} is archived.",
        )
    if not one.promoted:
        raise IndexRefused(
            422,
            "not_promoted",
            f"Only a promoted lesson can be {doing}; {entry_id} is {one.block.get('state')}.",
        )
    return one


async def pin(
    db: AsyncSession, project_id: str, project_root: Path, private_root: Path, entry_id: str
) -> Dict[str, Any]:
    """Pin a promoted lesson at the end of the pin order (FR-3, FR-15, FR-17, FR-19, FR-21).
    Pinning one already pinned changes nothing."""
    lessons, pins, holds, size = await _state(db, project_id, project_root, private_root)
    await _promoted_lesson(project_root, private_root, lessons, entry_id, "pinned")
    if entry_id not in pins:
        if entry_id in holds:
            raise IndexRefused(409, "held_out", HELD_OUT_MESSAGE)
        capacity = CAPACITY[size]
        if len(pins) >= capacity:
            raise IndexRefused(
                409,
                "index_full",
                f"The index is full at {capacity} lessons ({LABEL[size]}); unpin a lesson or "
                "choose a larger size first.",
                capacity=capacity,
            )
        last = await db.scalar(
            select(func.max(VaultIndexPin.position)).where(VaultIndexPin.project_id == project_id)
        )
        db.add(
            VaultIndexPin(
                project_id=project_id,
                entry_id=entry_id,
                position=(last or 0) + 1,
                pinned_at=datetime.now(timezone.utc),
            )
        )
        await db.flush()
        pins = [*pins, entry_id]
    return select_index(lessons, pins, holds, size)


async def unpin(
    db: AsyncSession, project_id: str, project_root: Path, private_root: Path, entry_id: str
) -> Dict[str, Any]:
    lessons, pins, holds, size = await _state(db, project_id, project_root, private_root)
    if entry_id not in pins:
        raise IndexRefused(404, "not_pinned", f"{entry_id} is not pinned.")
    await db.execute(
        delete(VaultIndexPin).where(
            VaultIndexPin.project_id == project_id, VaultIndexPin.entry_id == entry_id
        )
    )
    await db.flush()
    return select_index(lessons, [i for i in pins if i != entry_id], holds, size)


async def hold(
    db: AsyncSession, project_id: str, project_root: Path, private_root: Path, entry_id: str
) -> Dict[str, Any]:
    """Keep a promoted lesson out of the index (FR-21). Keeping out one already kept out changes
    nothing."""
    lessons, pins, holds, size = await _state(db, project_id, project_root, private_root)
    await _promoted_lesson(project_root, private_root, lessons, entry_id, "kept out")
    if entry_id in pins:
        raise IndexRefused(409, "pinned", PINNED_MESSAGE)
    if entry_id not in holds:
        db.add(
            VaultIndexHold(
                project_id=project_id, entry_id=entry_id, held_at=datetime.now(timezone.utc)
            )
        )
        await db.flush()
        holds = [*holds, entry_id]
    return select_index(lessons, pins, holds, size)


async def let_back(
    db: AsyncSession, project_id: str, project_root: Path, private_root: Path, entry_id: str
) -> Dict[str, Any]:
    lessons, pins, holds, size = await _state(db, project_id, project_root, private_root)
    if entry_id not in holds:
        raise IndexRefused(404, "not_held", f"{entry_id} is not kept out of the index.")
    await db.execute(
        delete(VaultIndexHold).where(
            VaultIndexHold.project_id == project_id, VaultIndexHold.entry_id == entry_id
        )
    )
    await db.flush()
    return select_index(lessons, pins, [i for i in holds if i != entry_id], size)


async def set_size(
    db: AsyncSession, project_id: str, project_root: Path, private_root: Path, size: Any
) -> Dict[str, Any]:
    """Choose the index size (FR-13), refused for any other value and for one holding fewer
    lessons than are pinned (FR-16); a refusal changes nothing."""
    if size not in CAPACITY:
        choices = ", ".join(f"{s} ({n})" for s, _label, n in SIZES)
        raise IndexRefused(
            422, "index_size_invalid", f"The index size is one of {choices}, not {size!r}."
        )
    lessons, pins, holds, _current = await _state(db, project_id, project_root, private_root)
    pinned = len(pins)
    if pinned > CAPACITY[size]:
        raise IndexRefused(
            409,
            "pins_exceed_size",
            f"{pinned} lessons are pinned and {LABEL[size]} holds {CAPACITY[size]}; some must "
            "be unpinned first.",
            pinned=pinned,
        )
    row = await db.get(VaultSettings, project_id)
    if row is None:
        row = VaultSettings(project_id=project_id, default_visibility=vault.DEFAULT_VISIBILITY)
        db.add(row)
    row.index_size = size
    await db.flush()
    return select_index(lessons, pins, holds, size)
