"""Trace spans are kept for a bounded window (`the-database-stays-fast-as-history-grows`, D4).

Measured on the operator's database: `trace_spans` grew about 10.8MB a day and was the largest
table after four days, with nothing pruning it. The Hub removes, for each project, every span that
started before the project's retention window, from its maintenance pass (`db_maintenance`), never
on a request's path.

Since `history-stays-bounded` (D1, D3) the window and its action are the project's `traces` history
policy, and the pass that removes spans is the traces kind of `history_retention.sweep`: deleted
under `delete`, archived and then removed under `archive`, and kept while an archive cannot be
written (FR-8). This module keeps the trace settings' bounds and `sweep`, the traces kind alone.

A span is judged by its own `start_time`, not its trace's start: an `aw.deliver` span can start
hours before the trace it is filed under (measured: up to ~18h), and "every span newer than the
window is still present" holds only span by span.
"""

from __future__ import annotations

from datetime import datetime
from typing import Dict, Optional

from . import history_retention

#: The window a project that never chose one keeps (`history_retention.DEFAULTS`).
DEFAULT_RETENTION_DAYS = history_retention.DEFAULTS["traces"][0]
MIN_RETENTION_DAYS = history_retention.MIN_WINDOW_DAYS
MAX_RETENTION_DAYS = history_retention.MAX_WINDOW_DAYS


async def sweep(now: Optional[datetime] = None) -> Dict[str, dict]:
    """One pass of the traces kind over every project. Returns, per project, its window, action,
    cutoff and the number of spans removed (`deleted`, whichever the action)."""
    report = await history_retention.sweep(now=now, kinds=("traces",))
    return {
        project_id: {**kinds["traces"], "deleted": kinds["traces"]["removed"]}
        for project_id, kinds in report.items()
        if "traces" in kinds
    }
