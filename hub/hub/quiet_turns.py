"""A Codex or Copilot turn that has gone quiet for an hour, made visible and never acted on.

`a-long-command-does-not-kill-a-codex-or-copilot-turn` FR-3 to FR-9. A turn has no time limit
(FR-1), so a turn that is stuck and a turn running something very long look the same from here;
the operator is told once the harness has sent nothing for `QUIET_SECONDS`, and ending the turn
stays theirs, through Stop.

- **Activity** is any message the harness sends for the turn (FR-4), streamed command output
  included: each transport's reader stamps `last_message_at` on every message it reads, and the
  turn loop hands that to `QuietWatch.check` on its periodic wake, so the check runs when nothing
  arrives at all. Nothing is recorded for it (FR-5).
- **Waiting on the operator is not quiet** (FR-6): while `run_waits` holds a wait for the run, the
  hour does not run, and a wait's begin and end are activity, so the hour counts from the moment a
  wait ended even when the loop could not look while it lasted (a Codex approval, awaited inline).
- **One notice per quiet period** (FR-9): `run_quiet` is published once, and `operator_notices`
  turns it into one notice of kind `fail`. `run_quiet_cleared` follows when the harness sends
  something, the turn ends or the operator presses Stop (FR-7); a later quiet hour raises anew.
- **It never acts** (FR-8): raising and clearing publish and keep state, nothing else.

The state is in memory, per run, for the reason `run_waits` is: the run and its turn live in this
process. The agent roster and the build read it with `notice_of`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from . import read_memo, run_waits

logger = logging.getLogger(__name__)

#: An hour with nothing from the harness. Fixed, with no setting (operator, 2026-11-29).
QUIET_SECONDS = 3600.0

QUIET_EVENT = "run_quiet"
QUIET_CLEARED_EVENT = "run_quiet_cleared"

Publish = Callable[[str, str, Dict[str, Any]], None]

#: run id -> the watch of its running turn.
_watches: Dict[str, "QuietWatch"] = {}


def loop_clock() -> float:
    """The clock the turn loops and the transports' readers stamp messages with."""
    try:
        return asyncio.get_running_loop().time()
    except RuntimeError:
        return time.monotonic()


def _publish(project_id: str, event_type: str, data: Dict[str, Any]) -> None:
    from .sse import sse_manager

    sse_manager.publish(project_id, event_type, data)


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


class QuietWatch:
    """The quiet hour of one running turn. Made when the turn starts; `end` when it ends."""

    def __init__(
        self,
        *,
        project_id: str,
        run_id: str,
        agent: str,
        task_id: Optional[str] = None,
        build_id: Optional[str] = None,
        publish: Optional[Publish] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.project_id = project_id
        self.run_id = run_id
        self.agent = agent
        self.task_id = task_id
        self.build_id = build_id
        self._publish = publish or _publish
        self._clock = clock or loop_clock
        self._last = self._clock()
        self._raised: Optional[Dict[str, Any]] = None
        self._ended = False
        _watches[run_id] = self

    @property
    def notice(self) -> Optional[Dict[str, Any]]:
        """The raised notice, or None while the turn is not quiet."""
        return dict(self._raised) if self._raised is not None else None

    def note_activity(self, at: Optional[float] = None) -> None:
        """The harness sent something at *at* (default now): the hour starts again from there."""
        if self._ended:
            return
        moment = self._clock() if at is None else at
        if moment <= self._last:
            return
        self._last = moment
        self._clear("activity")

    def check(self, activity_at: Optional[float] = None) -> None:
        """The turn loop's periodic look: *activity_at* is when the harness last sent anything."""
        if self._ended:
            return
        if activity_at is not None:
            self.note_activity(activity_at)
        now = self._clock()
        if run_waits.paused(self.run_id):
            self.note_activity(now)
            return
        quiet_for = now - self._last
        if self._raised is None and quiet_for >= QUIET_SECONDS:
            self._raise(quiet_for)

    def stop(self) -> None:
        """The operator pressed Stop: the notice goes now, and the ending turn raises no other."""
        self.end("stopped")

    def end(self, reason: str = "ended") -> None:
        """The turn is over, for any reason. Idempotent."""
        if self._ended:
            return
        self._clear(reason)
        self._ended = True
        if _watches.get(self.run_id) is self:
            del _watches[self.run_id]

    def _fields(self) -> Dict[str, Any]:
        return {
            "agent": self.agent,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "build_id": self.build_id,
        }

    def _raise(self, quiet_for: float) -> None:
        now = datetime.now(timezone.utc)
        self._raised = {
            **self._fields(),
            "quiet_seconds": int(quiet_for),
            "quiet_since": _iso(now - timedelta(seconds=quiet_for)),
            "raised_at": _iso(now),
        }
        self._send(QUIET_EVENT, dict(self._raised))

    def _clear(self, reason: str) -> None:
        if self._raised is None:
            return
        self._raised = None
        self._send(QUIET_CLEARED_EVENT, {**self._fields(), "reason": reason})

    def _send(self, event_type: str, data: Dict[str, Any]) -> None:
        # The notice lives in this process, not in a row, so the memoized roster and build reads
        # are moved on here rather than by the announcement, which may fail or not be sent.
        read_memo.bump()
        # A notice that cannot be published must not touch the turn (FR-8).
        try:
            self._publish(self.project_id, event_type, data)
        except Exception:
            logger.exception("publishing %s for run %s failed", event_type, self.run_id)


def note_activity(run_id: Optional[str]) -> None:
    """Activity for *run_id*'s turn seen outside its loop (an operator wait begun or ended)."""
    watch = _watches.get(run_id) if run_id else None
    if watch is not None:
        watch.note_activity()


def notice_of(run_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The quiet notice *run_id*'s turn shows now, or None."""
    watch = _watches.get(run_id) if run_id else None
    return watch.notice if watch is not None else None


def notices(project_id: str) -> List[Dict[str, Any]]:
    """Every quiet notice *project_id*'s running turns show now."""
    found = []
    for watch in list(_watches.values()):
        if watch.project_id == project_id:
            notice = watch.notice
            if notice is not None:
                found.append(notice)
    return found
