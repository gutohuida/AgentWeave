"""Reopen every conversation the Hub archived in one project: the rollback of the archive sweep.

`screens-stop-repeating-work-on-every-read` (FR-11, FR-12). The Hub archives the conversations it
created once they are finished (`hub/hub/conversation_archive.py`) and records each as
`archived_by = 'hub'`. This reopens those, and only those: a conversation the operator archived,
or one a cutover or an agent's removal archived, is left as it is.

Run it from `hub/`, with `DATABASE_URL` naming the database, and with the Hub stopped, or its next
stall sweep archives them again (the sweep reads the same rule):

    cd hub && DATABASE_URL=sqlite+aiosqlite:///... py -3.11 ../scripts/unarchive_hub_archived.py \\
        --project proj-... [--dry-run]

Before `alembic downgrade 0194`, which drops `archived_by`, run this first: after it, nothing tells
the Hub's archiving from the operator's.
"""

from __future__ import annotations

import argparse
import asyncio
import sys


async def unarchive_project(project_id: str, *, dry_run: bool) -> int:
    from sqlalchemy import select

    from hub.conversations import ARCHIVED_BY_HUB, unarchive
    from hub.db.engine import async_session_factory
    from hub.db.models import Conversation
    from hub.utils import persist_event

    async with async_session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(Conversation).where(
                        Conversation.project_id == project_id,
                        Conversation.lifecycle == "archived",
                        Conversation.archived_by == ARCHIVED_BY_HUB,
                    )
                )
            )
            .scalars()
            .all()
        )
        if dry_run or not rows:
            return len(rows)
        ids = [row.id for row in rows]
        for row in rows:
            unarchive(row)
        await persist_event(
            db,
            project_id,
            "conversations_auto_unarchived",
            {"conversation_ids": ids, "by": "scripts/unarchive_hub_archived.py"},
            commit=False,
        )
        await db.commit()
        return len(ids)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", required=True, help="the project id (proj-...)")
    parser.add_argument("--dry-run", action="store_true", help="count, change nothing")
    args = parser.parse_args()
    count = asyncio.run(unarchive_project(args.project, dry_run=args.dry_run))
    verb = "would reopen" if args.dry_run else "reopened"
    print(f"{verb} {count} conversation(s) the Hub archived in {args.project}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
