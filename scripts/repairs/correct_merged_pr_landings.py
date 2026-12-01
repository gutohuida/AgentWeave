"""One-time correction of this project's merged pull-request builds (FR-12, D4).

Lists by default; changes nothing unless run with --apply. Applying first writes a backup of the
database beside it (SQLite's online backup), prints its path, and waits up to 30 seconds for the
write lock, giving up with nothing changed if the Hub holds it. It only appends landing rows: no
existing row is edited or deleted, so the history stays readable.

    py -3.11 scripts/repairs/correct_merged_pr_landings.py --db <path> --project proj-d85a82bf4216 [--apply]

For each approved task of a build whose pull request merged, from its own landing records:
  * a record of being pushed to, or landing in, the merged pull request -> landed in it;
  * records saying only that its approval named no commit -> 'nothing to land';
  * LOCDN-1 (task-acebd5a228bc) -> landed in pull request #17 (confirmed by the operator,
    2026-12-01: its work reached #17 though no push of its own was recorded);
  * any other task is listed and left unchanged.
A task whose latest record already reads landed or 'nothing to land' is not changed, so applying
again changes nothing.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

#: Operator-confirmed, 2026-12-01: LOCDN-1's work reached pull request #17.
OPERATOR_CONFIRMED = {"task-acebd5a228bc"}

#: `pull_requests.NOTHING_TO_PUSH`, and the older wording a PR build recorded before it.
NOTHING_TO_PUSH = "approval named no commit of the task's work, so there is nothing to land"
OLD_NOTHING_PREFIX = "nothing to push"
#: Reasons that already count a `not_landed` task as done (`landing_queue.nothing_to_land`).
DONE_NOT_LANDED_PREFIXES = (
    NOTHING_TO_PUSH,
    "nothing to merge",
    "no task branch",
    "not a repository",
    "this build lands nowhere",
)
CORRECTED = "corrected 2026-12: merged in pull request #{n}"

Row = Dict[str, Optional[str]]


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fmt(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


def _is_done(state: Optional[str], reason: str) -> bool:
    if state is None or state == "landed":
        return True
    low = reason.lower()
    return state == "not_landed" and low.startswith(
        tuple(p.lower() for p in DONE_NOT_LANDED_PREFIXES)
    )


def plan(conn: sqlite3.Connection, project: str) -> List[dict]:
    """One entry per approved task of a merged-PR build: its current reading and the change."""
    conn.row_factory = sqlite3.Row
    builds = conn.execute(
        "SELECT id, pr_number FROM builds WHERE project_id = ? AND pr_state = 'merged'",
        (project,),
    ).fetchall()
    entries: List[dict] = []
    for build in builds:
        tasks = conn.execute(
            "SELECT id, readable_id, title FROM tasks"
            " WHERE project_id = ? AND build_id = ? AND status = 'approved'"
            " ORDER BY created_at, id",
            (project, build["id"]),
        ).fetchall()
        landings: Dict[str, List[sqlite3.Row]] = {}
        for task in tasks:
            landings[task["id"]] = conn.execute(
                "SELECT * FROM task_landings WHERE task_id = ? ORDER BY created_at, id",
                (task["id"],),
            ).fetchall()
        # The merge commit the PR's tasks were recorded landed as, for a task with none of its own.
        merge_sha = next(
            (
                row["landed_sha"]
                for rows in landings.values()
                for row in rows
                if row["state"] == "landed"
                and row["landed_sha"]
                and (row["reason"] or "").startswith("merged on GitHub in pull request")
            ),
            None,
        )
        for task in tasks:
            rows = landings[task["id"]]
            label = task["readable_id"] or task["id"]
            entry = {
                "task_id": task["id"],
                "label": label,
                "title": task["title"],
                "pr": build["pr_number"],
                "merge_sha": merge_sha,
                "action": None,
                "current": "",
                "new": "",
                "reason": "",
            }
            entries.append(entry)
            latest = rows[-1] if rows else None
            entry["current"] = (
                f"{latest['state']}: {latest['reason']}" if latest is not None else "no landing"
            )
            if latest is None or _is_done(latest["state"], latest["reason"] or ""):
                entry["reason"] = "already reads landed or nothing to land (or never had a landing)"
                continue
            pushed = [
                r
                for r in rows
                if r["state"] == "pushed"
                or (r["state"] == "sent_back" and r["landed_sha"])
                or (
                    r["state"] == "landed"
                    and (r["reason"] or "").startswith("merged on GitHub in pull request")
                )
            ]
            only_nothing = all(
                r["state"] == "not_landed"
                and (r["reason"] or "").lower().startswith(OLD_NOTHING_PREFIX)
                for r in rows
            )
            if pushed or task["id"] in OPERATOR_CONFIRMED:
                entry["action"] = "landed"
                entry["new"] = f"landed in pull request #{build['pr_number']}" + (
                    " (operator-confirmed)" if not pushed else ""
                )
            elif only_nothing:
                entry["action"] = "nothing"
                entry["new"] = "nothing to land"
            else:
                entry["reason"] = "records name no push, no merge and no no-commit approval"
    return entries


def apply(conn: sqlite3.Connection, project: str, entries: List[dict]) -> int:
    changed = 0
    for entry in entries:
        if entry["action"] is None:
            continue
        task_id = entry["task_id"]
        last = conn.execute(
            "SELECT MAX(created_at) FROM task_landings WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
        created = _now()
        if last and _fmt(created) <= str(last):
            created = datetime.fromisoformat(str(last)) + timedelta(microseconds=1)
        stamp = _fmt(created)
        landed = entry["action"] == "landed"
        conn.execute(
            "INSERT INTO task_landings (id, project_id, task_id, batch_id, state, kind, targets,"
            " order_key, unchecked, override_reason, override_by, actor_kind, actor, waits_on,"
            " reason, landed_sha, ci, created_at, updated_at, ended_at)"
            " VALUES (?, ?, ?, NULL, ?, 'retry', NULL, ?, 0, NULL, NULL, 'system',"
            " 'correct_merged_pr_landings', NULL, ?, ?, NULL, ?, ?, ?)",
            (
                f"land-{uuid.uuid4().hex[:12]}",
                project,
                task_id,
                "landed" if landed else "not_landed",
                created.replace(tzinfo=timezone.utc).timestamp(),
                CORRECTED.format(n=entry["pr"]) if landed else NOTHING_TO_PUSH,
                entry["merge_sha"] if landed else None,
                stamp,
                stamp,
                stamp,
            ),
        )
        changed += 1
    return changed


def backup(db: Path) -> Path:
    stamp = _now().strftime("%Y%m%d-%H%M%S")
    target = db.with_name(f"{db.name}.before-pr-landing-correction-{stamp}")
    src = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return target


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--db", required=True, type=Path, help="the Hub database (or a copy)")
    parser.add_argument("--project", required=True, help="project id, e.g. proj-d85a82bf4216")
    parser.add_argument("--apply", action="store_true", help="append the records (default: list)")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if not args.db.is_file():
        print(f"no such database: {args.db}", file=sys.stderr)
        return 2

    # Listing opens the file read-only, so it cannot change it.
    ro = sqlite3.connect(f"file:{args.db.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        entries = plan(ro, args.project)
    finally:
        ro.close()
    for e in entries:
        if e["action"]:
            print(f"{e['task_id']} ({e['label']}) {e['title']}: {e['current']} -> {e['new']}")
        elif not e["reason"].startswith("already"):
            print(f"left: {e['task_id']} ({e['label']}) {e['reason']}")
    todo = sum(1 for e in entries if e["action"])
    print(f"{todo} task(s) to change, {len(entries) - todo} left")
    if not args.apply:
        return 0
    if not todo:
        print("nothing to apply")
        return 0

    path = backup(args.db)
    print(f"backup: {path}")
    conn = sqlite3.connect(str(args.db), timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            print(f"gave up, nothing changed: the database is locked ({exc})", file=sys.stderr)
            return 1
        # Plan again under the lock so a concurrent change cannot be double-corrected.
        entries = plan(conn, args.project)
        n = apply(conn, args.project, entries)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    print(f"applied: {n} landing record(s) appended")
    return 0


if __name__ == "__main__":
    sys.exit(main())
