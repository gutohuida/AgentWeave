"""The vault index every turn carries, and the log of what each run's index showed
(`every-turn-carries-a-small-vault-index`, task `turn-index`).

Every run of every profile on every runner carries a `### Knowledge vault` section in the per-turn
part of its context: the operator's pinned lessons, then promoted lessons by their decaying use
score, at most as many as the project's index size holds, then the tool line (FR-1, FR-2, FR-4 to
FR-7). The lessons are chosen by `vault_pins.select_index`, the same selection the index route
answers, so the view and the turn cannot disagree. Assembling it reads only the lessons' records,
the pins, the holds and the size, never the whole vault map (FR-12).

It fails open (FR-11): a vault or pin list that cannot be read leaves the section out and the turn
starts. What each run was shown, left out and why is staged in `vault_index_shows` beside the run
(FR-9, FR-10), so a dashboard can join it to `vault_reads` on `run_id`.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from . import project_workspace, vault, vault_pins
from .db.models import VaultIndexShow

logger = logging.getLogger(__name__)

#: `vault_index_shows.outcome` (Contract).
SHOWN, LEFT_OUT, NONE, FAILED = "shown", "left_out", "none", "failed"
#: `vault_index_shows.reason`: why a lesson was left out, or what could not be read (Contract), and
#: on a `none` row of a vault holding no entry, where the turn carried no section at all.
INDEX_FULL, HELD_OUT = "index_full", "held_out"
VAULT_UNREADABLE, PINS_UNREADABLE = "vault_unreadable", "pins_unreadable"
VAULT_EMPTY = "vault_empty"


@dataclass
class TurnIndex:
    """A turn's section (`lines`, empty when the turn carries none) and the log rows describing it,
    each `{entry_id, position, outcome, reason}`, for `record` to stage against the run."""

    lines: List[str] = field(default_factory=list)
    rows: List[Dict[str, Any]] = field(default_factory=list)


def _row(
    outcome: str,
    *,
    entry_id: Optional[str] = None,
    position: Optional[int] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    return {"entry_id": entry_id, "position": position, "outcome": outcome, "reason": reason}


def from_selection(selection: Dict[str, Any]) -> TurnIndex:
    """The section and log rows for *selection* (`vault_pins.select_index`'s body): pins then
    ranked lessons shown in that order, those that did not fit and those kept out left out, and a
    `none` row when nothing was shown."""
    listed = [*selection["pinned"], *selection["ranked"]]
    rows = [
        _row(SHOWN, entry_id=one["entry_id"], position=n) for n, one in enumerate(listed, start=1)
    ]
    rows += [
        _row(LEFT_OUT, entry_id=one["entry_id"], reason=INDEX_FULL)
        for one in selection["did_not_fit"]
    ]
    rows += [
        _row(LEFT_OUT, entry_id=one["entry_id"], reason=HELD_OUT) for one in selection["held_out"]
    ]
    if not listed:
        rows.insert(0, _row(NONE))
    return TurnIndex(vault.render_turn_index(listed), rows)


async def turn_index(
    db: AsyncSession, project_id: str, now: Optional[datetime] = None
) -> TurnIndex:
    """The project's index as this turn carries it. Never raises: what cannot be read leaves the
    section out and is named in a `failed` row (FR-11). Reads only; a stale pin or hold is left out
    of the selection here and deleted by the index route's next read."""
    try:
        workspace = await project_workspace.resolve_project_workspace(db, project_id)
        settings = await vault.get_settings(db, project_id)
        listed, lessons = await asyncio.to_thread(
            vault.turn_index_inputs,
            workspace.root,
            Path(settings["effective_private_location"]),
        )
    except Exception as exc:  # noqa: BLE001 -- knowledge delivery is an aid; the turn starts
        logger.warning("Vault index left out of %s's context: %s", project_id, exc)
        return TurnIndex(rows=[_row(FAILED, reason=VAULT_UNREADABLE)])
    if not listed:
        return TurnIndex(rows=[_row(NONE, reason=VAULT_EMPTY)])
    try:
        # Under a savepoint, so a failed read leaves the turn's transaction usable.
        async with db.begin_nested():
            pins = await vault_pins.pin_ids(db, project_id)
            holds = await vault_pins.hold_ids(db, project_id)
            size = await vault_pins.get_size(db, project_id)
    except Exception as exc:  # noqa: BLE001 -- as above
        logger.warning("Vault index pins of %s could not be read: %s", project_id, exc)
        return TurnIndex(rows=[_row(FAILED, reason=PINS_UNREADABLE)])
    selection = vault_pins.select_index(vault_pins.lessons_by_id(lessons), pins, holds, size, now)
    return from_selection(selection)


async def record(
    db: AsyncSession, project_id: str, run_id: str, rows: Sequence[Dict[str, Any]]
) -> None:
    """Stage *rows* for *run_id* in *db*'s transaction, to commit with the run. Never raises:
    written under a savepoint, so a failure (the table absent after a downgrade) leaves the
    caller's transaction whole."""
    if not rows:
        return
    try:
        async with db.begin_nested():
            db.add_all(
                VaultIndexShow(
                    id=f"vshow-{uuid.uuid4().hex[:12]}",
                    project_id=project_id,
                    run_id=run_id,
                    **row,
                )
                for row in rows
            )
            await db.flush()
    except Exception:  # noqa: BLE001 -- the log is an aid; the turn still starts
        logger.warning("vault index log failed for run %s", run_id, exc_info=True)
