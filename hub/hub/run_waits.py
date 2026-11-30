"""The operator waits a run is blocked on, so its quiet hour does not count them.

`a-long-command-does-not-kill-a-codex-or-copilot-turn` FR-6 (first written for the retired turn
clock, F783). In memory, because the run and its quiet watch live in this process and a Hub restart
ends both. A wait is begun where the Hub learns the run is waiting (the agent ask route, for a
blocking question; the permission card the RPC executor opens, for a Codex approval or a Copilot
Ask me card) and ended where it learns it is not (answer, decline, the wait-ended report, the
card's answer or expiry, the turn's end). A wait that is never ended is harmless: `paused` never
counts one past its `until`, and `begin` drops expired waits as it goes.

Beginning or ending a wait is activity for the run's quiet watch (`quiet_turns`): a Codex
approval is awaited inline, so its turn loop cannot see the wait while it lasts, and the hour has
to count from the moment it ended.
"""

from __future__ import annotations

import time
from typing import Dict, Optional

#: run id -> wait key -> wall-clock second the wait ends by itself.
_waits: Dict[str, Dict[str, float]] = {}


def _note_activity(run_id: str) -> None:
    # Imported here: `quiet_turns` reads this module.
    from . import quiet_turns

    quiet_turns.note_activity(run_id)


def begin(run_id: Optional[str], key: str, until: float) -> None:
    """Record that *run_id* is waiting on the operator for *key* until *until* (epoch seconds)."""
    if not run_id:
        return
    now = time.time()
    for other in list(_waits):
        live = {k: end for k, end in _waits[other].items() if end > now}
        if live:
            _waits[other] = live
        else:
            del _waits[other]
    _waits.setdefault(run_id, {})[key] = until
    _note_activity(run_id)


def end(run_id: Optional[str], key: str) -> None:
    """The wait on *key* is over: answered, declined, given up on, or its card answered."""
    if not run_id:
        return
    # Even when the wait was already swept as expired: it ended now, as far as the hour goes.
    _note_activity(run_id)
    waits = _waits.get(run_id)
    if waits is None:
        return
    waits.pop(key, None)
    if not waits:
        _waits.pop(run_id, None)


def clear(run_id: Optional[str]) -> None:
    """The run's turn is over; nothing it waited on can pause it any more."""
    if run_id:
        _waits.pop(run_id, None)


def paused(run_id: Optional[str], now: Optional[float] = None) -> bool:
    """Whether *run_id* is waiting on the operator at *now* (epoch seconds, default the present)."""
    if not run_id:
        return False
    waits = _waits.get(run_id)
    if not waits:
        return False
    moment = time.time() if now is None else now
    return any(until > moment for until in waits.values())
