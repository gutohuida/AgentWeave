"""A build: how an approved document is built, by whom, within what
(`a-build-has-a-driver-a-level-and-its-people`, slice D of "Flows that do not stall").

The operator chooses, when they press Build, a **driver** that hands out the work (the Hub's flow,
a lead agent, or nobody: by hand), a **level** (Fast: the builder or the lead approves; Reviewed:
anyone but the builder; Gated: as today, evidence accepted per requirement), the **builders** the
work may go to, a **reviewer pool**, a **lead**, a **budget cap**, a **window** and where the work
**lands**. This module owns that record and the level policy (design D1). It decides no move:
`task_transition_service.decide_move` stays the one decision and reads the level from here, and
`requirement_gate` keeps the evidence decision, reading the level's rule (`rigor_for_level`).

A task outside any build (`build_id` null) records no level and is judged by `sketch`'s rule since
document rigor retired (`amendments-main-watch-and-the-next-slice`, D3), unless that retirement's
migration recorded a level for it (an open task of a `contract`/`gate` document).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from . import spec_rigor
from .db.models import AIJob, Build, InboundQueueEntry, Loop, Run, SpecDocument, Task, TurnUsage
from .spend import Spend, grouped_columns
from .sse import defer_broadcast
from .task_transitions import CLAIMABLE_STATUSES, TERMINAL_STATUSES
from .utils import short_id

logger = logging.getLogger(__name__)

# --- the choices ---------------------------------------------------------------------------------

DRIVER_FLOW = "flow"
DRIVER_LEAD = "lead"
DRIVER_HAND = "hand"
DRIVERS: Tuple[str, ...] = (DRIVER_FLOW, DRIVER_LEAD, DRIVER_HAND)

FAST = "fast"
REVIEWED = "reviewed"
GATED = "gated"
LEVELS: Tuple[str, ...] = (FAST, REVIEWED, GATED)

LANDING_MAIN = "main"
LANDING_NOWHERE = "nowhere"
#: One GitHub pull request against the project's main branch (`a-build-lands-as-one-pull-
#: request`); only in a project whose `pr_landing` setting is on (FR-1).
LANDING_PULL_REQUEST = "pull_request"
LANDINGS: Tuple[str, ...] = (LANDING_MAIN, LANDING_NOWHERE, LANDING_PULL_REQUEST)

RUNNING = "running"
STOPPED = "stopped"
FINISHED = "finished"

#: The integration record's reason for a task of a build that lands nowhere (`landing`).
LANDS_NOWHERE = "the build lands nowhere, so its approved work is not merged into any branch"

#: The integration record's reason where a pull request build's landing reaches the merge path
#: anyway: never merged into main, which is what landing as a PR exists to avoid. Its approved work
#: is pushed to the PR (`pull_requests.land`); the landing queue routes it there first.
LANDS_ON_A_PULL_REQUEST = (
    "the build lands as a pull request, so its approved work is not merged into main by the Hub"
)

#: The evidence rule each level implies (design D1): Fast as `sketch` (silent), Reviewed as
#: `contract` (reported, never refused), Gated as `gate` (refused until accepted).
_RIGOR = {FAST: spec_rigor.SKETCH, REVIEWED: spec_rigor.CONTRACT, GATED: spec_rigor.GATE}

MICROS = 1_000_000


def now() -> datetime:
    """The clock a build's window is judged against (a seam: tests freeze it)."""
    return datetime.now(timezone.utc)


def rigor_for_level(level: Optional[str]) -> Optional[str]:
    """The evidence rule *level* implies, or None for a task that records no level."""
    return _RIGOR.get(level or "")


def usd(micros: Optional[int]) -> Optional[float]:
    return None if micros is None else round(micros / MICROS, 6)


def micros_of(dollars: Optional[float]) -> Optional[int]:
    return None if dollars is None else int(round(float(dollars) * MICROS))


# --- reads ---------------------------------------------------------------------------------------


def host_view(setting: str) -> Dict[str, str]:
    """`{key, name}` of the host a project's *setting* selects, for text that says where an answer
    came from. `auto` is the first host the Hub asks; a setting naming no host reads as that too."""
    from .pr_hosts import base

    try:
        host = base.host_for(setting) if setting != base.AUTO else base.hosts()[0]
    except ValueError:
        host = base.hosts()[0]
    return {"key": host.key, "name": host.name}


async def project_pr_host(session: AsyncSession, project_id: str) -> str:
    """The project's pull-request host setting (`auto` where it has none)."""
    from .db.models import Project

    project = await session.get(Project, project_id)
    return (project.pr_host if project is not None else None) or "auto"


def pull_request_view(build: Build, pr_host: str = "auto") -> Optional[Dict[str, Any]]:
    """The build's pull request as the build reads it (FR-13): its number, link, state, when the Hub
    last asked its host, the host's last error and CI's last result on its head commit, and the
    `host` ({key, name}) *pr_host* selects. None for a build that does not land as one."""
    if build.landing != LANDING_PULL_REQUEST:
        return None
    return {
        "host": host_view(pr_host),
        "number": build.pr_number,
        "url": build.pr_url,
        "state": build.pr_state,
        "last_asked_at": _iso(build.pr_last_asked_at),
        "error": build.pr_error,
        # CI on the head commit (`the-pr-s-ci-is-the-full-check`): `{state, head_sha, checks,
        # last_asked_at, error}`, None until a push with the project's CI setting on.
        "ci": build.pr_ci,
    }


async def running_build(session: AsyncSession, document_id: str) -> Optional[Build]:
    return (
        (
            await session.execute(
                select(Build).where(Build.document_id == document_id, Build.state == RUNNING)
            )
        )
        .scalars()
        .first()
    )


async def builds_of(session: AsyncSession, document_id: str) -> List[Build]:
    """Every build of a document, newest first."""
    return list(
        (
            await session.execute(
                select(Build)
                .where(Build.document_id == document_id)
                .order_by(Build.created_at.desc(), Build.id.desc())
            )
        )
        .scalars()
        .all()
    )


async def _links_of(
    session: AsyncSession, workspace: Optional[Any], document_ids: Set[str]
) -> Dict[str, Dict[str, Any]]:
    """`{document id: {"roadmap": ..., "capabilities": [...]}}` for the Spec home's build rows
    (`spec-home-shows-what-is-being-built...`, FR-3): the roadmap slice and the capabilities each
    document's stored payload names, resolved to titles. A document whose file cannot be read, or
    that names nothing, has no entry."""
    from . import spec_capability_links, spec_reading

    payloads = await spec_reading.payloads_for_documents(session, workspace, document_ids)
    named: Dict[str, Tuple[Optional[Dict[str, Any]], List[str]]] = {}
    wanted: Set[str] = set()
    for document_id, stored in payloads.items():
        roadmap = (stored or {}).get("roadmap")
        if not (isinstance(roadmap, dict) and roadmap.get("document") and roadmap.get("slice")):
            roadmap = None
        link = spec_capability_links.named(stored)
        paths = list(link["changes"]) if link else []
        named[document_id] = (roadmap, paths)
        wanted.update(paths)
        if roadmap:
            wanted.add(str(roadmap["document"]))
    if not wanted:
        return {}
    by_path = {
        path: (doc_id, title)
        for path, doc_id, title in (
            await session.execute(
                select(SpecDocument.path, SpecDocument.id, SpecDocument.title).where(
                    SpecDocument.path.in_(wanted)
                )
            )
        ).all()
    }
    road_paths = {str(r["document"]) for r, _ in named.values() if r} & set(by_path)
    stored = await spec_reading.payloads_for_documents(
        session, workspace, [by_path[p][0] for p in road_paths]
    )
    slices: Dict[str, Dict[str, str]] = {
        p: {
            str(s.get("key")): str(s.get("title") or "")
            for s in ((stored.get(by_path[p][0]) or {}).get("slices") or [])
            if isinstance(s, dict)
        }
        for p in road_paths
    }
    found: Dict[str, Dict[str, Any]] = {}
    for document_id, (roadmap, paths) in named.items():
        entry: Dict[str, Any] = {"roadmap": None, "capabilities": []}
        if roadmap:
            road_path, key = str(roadmap["document"]), str(roadmap["slice"])
            if road_path in by_path:
                entry["roadmap"] = {
                    "path": road_path,
                    "title": by_path[road_path][1],
                    "slice": {"key": key, "title": slices[road_path].get(key, "")},
                }
        entry["capabilities"] = [{"path": p, "title": by_path[p][1]} for p in paths if p in by_path]
        found[document_id] = entry
    return found


async def project_rows(
    session: AsyncSession,
    project_id: str,
    workspace: Optional[Any] = None,
    build_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Every build of every document in the project, running and ended, whatever drives it, one
    row each (`the-side-panel-s-running-tab`, FR-2): the document's title, the build's loop where it
    has one, its tasks' progress and the blocking questions its work is waiting on.

    Newest first, the order `builds_of` gives one document's. Titles, loops, task counts and
    questions are each one grouped read, not one per document; only the spend is read per build.
    With a `workspace`, each row also names the roadmap slice and capabilities its document's file
    holds (`roadmap`, `capabilities`); without one they are null and empty. With a `build_id`,
    only that build's row."""
    from .db.models import AIJob, Question

    builds = list(
        (
            await session.execute(
                select(Build)
                .where(
                    Build.project_id == project_id,
                    *([Build.id == build_id] if build_id is not None else []),
                )
                .order_by(Build.created_at.desc(), Build.id.desc())
            )
        )
        .scalars()
        .all()
    )
    if not builds:
        return []
    build_ids = [b.id for b in builds]
    document_ids = {b.document_id for b in builds}
    docs = {
        doc_id: (title, path)
        for doc_id, title, path in (
            await session.execute(
                select(SpecDocument.id, SpecDocument.title, SpecDocument.path).where(
                    SpecDocument.id.in_(document_ids)
                )
            )
        ).all()
    }
    titles = {doc_id: pair[0] for doc_id, pair in docs.items()}
    links = await _links_of(session, workspace, document_ids) if workspace is not None else {}
    loops: Dict[str, Tuple[Loop, Optional[AIJob]]] = {}
    loop_ids = {b.loop_id for b in builds if b.loop_id}
    if loop_ids:
        for loop, job in (
            await session.execute(
                select(Loop, AIJob)
                .join(AIJob, AIJob.id == Loop.job_id)
                .where(Loop.id.in_(loop_ids))
            )
        ).all():
            loops[loop.id] = (loop, job)

    # Done is approved and landed; an approved task not landed yet counts as landing (FR-4).
    from . import landing_queue

    counts: Dict[str, Dict[str, int]] = {}
    for build_id, task_status, number in (
        await session.execute(
            select(Task.build_id, Task.status, func.count(Task.id))
            .where(Task.build_id.in_(build_ids))
            .group_by(Task.build_id, Task.status)
        )
    ).all():
        entry = counts.setdefault(build_id, {"total": 0, "done": 0, "landing": 0})
        entry["total"] += number
        if task_status == "approved":
            entry["done"] += number
    # Each task on its way to main, or sent back by its landing, with that landing's state and
    # reason (FR-6), in the order the build's tasks were created.
    on_the_way: Dict[str, List[Dict[str, Any]]] = {}
    states = await landing_queue.landing_states(session, Task.build_id.in_(build_ids))
    if states:
        # Each landing task's stage and check state, from the task list's own derivation, so the
        # Running panel words it as the board does (`task-stages-in-the-build-view-and-dependency-
        # map` FR-11).
        from .api.v1.tasks import task_stage_reads

        stage_of = await task_stage_reads(session, project_id, list(states))
        for task in (
            (
                await session.execute(
                    select(Task).where(Task.id.in_(list(states))).order_by(Task.created_at, Task.id)
                )
            )
            .scalars()
            .all()
        ):
            state, reason = states[task.id]
            if task.status == "approved":
                counts[task.build_id]["done"] -= 1
                counts[task.build_id]["landing"] += 1
            on_the_way.setdefault(task.build_id, []).append(
                {
                    "task_id": task.id,
                    "display_id": task.display_id,
                    "title": task.title,
                    "status": task.status,
                    "landing_state": state,
                    "reason": reason[:500],
                    "stage": stage_of.get(task.id, {}).get("stage"),
                    "check_state": stage_of.get(task.id, {}).get("check_state"),
                }
            )

    # Which build each open question belongs to: the task it parked, a run bound to one of the
    # build's tasks, or the lead's build conversation.
    task_build = dict(
        (
            await session.execute(
                select(Task.id, Task.build_id).where(Task.build_id.in_(build_ids))
            )
        ).all()
    )
    lead_build = {b.lead_conversation_id: b.id for b in builds if b.lead_conversation_id}
    run_build = dict(
        (
            await session.execute(
                select(Run.id, Run.task_id).where(
                    Run.project_id == project_id, Run.task_id.in_(list(task_build))
                )
            )
        ).all()
    )
    questions: Dict[str, List[Question]] = {}
    waiting = (
        (
            await session.execute(
                select(Question)
                .where(
                    Question.project_id == project_id,
                    Question.blocking.is_(True),
                    Question.answered.is_(False),
                    Question.declined.is_(False),
                    Question.wait_ended_at.is_(None),
                )
                .order_by(Question.created_at, Question.id)
            )
        )
        .scalars()
        .all()
    )
    for question in waiting:
        owner = (
            task_build.get(question.blocked_task_id)
            or task_build.get(run_build.get(question.created_by_run_id))
            or lead_build.get(question.conversation_id)
        )
        if owner:
            questions.setdefault(owner, []).append(question)

    from . import build_needs

    needs = await build_needs.needs_of_builds(session, project_id, builds)
    moving = await _tasks_in_motion(
        session, project_id, [b.id for b in builds if b.state == RUNNING], states
    )
    spent_by = await spends(session, builds)
    rows: List[Dict[str, Any]] = []
    for build in builds:
        pair = loops.get(build.loop_id or "")
        asked = questions.get(build.id, [])
        tally = spent_by[build.id]
        spent, unpriced = tally.usd_micros or 0, tally.unpriced_turns
        progress = counts.get(build.id, {"total": 0, "done": 0, "landing": 0})
        rows.append(
            {
                "id": build.id,
                "document_id": build.document_id,
                "document_title": titles.get(build.document_id) or "",
                "document_path": (docs.get(build.document_id) or ("", ""))[1],
                "finished_at": _iso(build.stopped_at) if build.state == FINISHED else None,
                "roadmap": links.get(build.document_id, {}).get("roadmap"),
                "capabilities": links.get(build.document_id, {}).get("capabilities", []),
                "state": build.state,
                "driver": build.driver,
                "level": build.level,
                "lead": build.lead,
                "loop_id": build.loop_id,
                "loop": (
                    {
                        "id": pair[0].id,
                        "name": pair[1].name if pair[1] is not None else "",
                        "enabled": bool(pair[1].enabled) if pair[1] is not None else False,
                    }
                    if pair
                    else None
                ),
                "tasks_total": progress["total"],
                "tasks_done": progress["done"],
                "tasks_landing": progress["landing"],
                "landings": on_the_way.get(build.id, []),
                "spent_usd": usd(spent),
                "unpriced_turns": unpriced,
                "spend": tally.view(),
                "stop_reason": build.stop_reason,
                "created_at": _iso(build.created_at),
                "stopped_at": _iso(build.stopped_at),
                # What the build needs from the operator (`build_needs`, the build read's own),
                # and whether they dismissed it from the sidebar since it began needing that.
                "needs_operator": needs[build.id].build,
                "attention_dismissed": build_needs.attention_dismissed(build, needs[build.id]),
                # A few words on what it is doing now (`overview-at-a-glance...`, FR-8, D8).
                "stage_words": stage_words(
                    build, needs[build.id].build, bool(asked), moving.get(build.id, [])
                ),
                "open_questions": len(asked),
                "question": (
                    {
                        "id": asked[0].id,
                        "question": asked[0].question,
                        "from_agent": asked[0].from_agent,
                        "conversation_id": asked[0].conversation_id,
                        "created_at": _iso(asked[0].created_at),
                    }
                    if asked
                    else None
                ),
            }
        )
    return rows


#: How far along an unfinished task is, for `stage_words`: the highest wins, the earliest-created
#: task breaking a tie. Each with the words that name it.
_MOTION_RANK = {"landing": 5, "held": 4, "checking": 3, "reviewing": 2, "building": 1, "waiting": 0}
_MOTION_WORDS = {
    "landing": "Landing task {}",
    "held": "Holding the landing of task {}",
    "checking": "Checking task {}",
    "reviewing": "Reviewing task {}",
    "building": "Building task {}",
    "waiting": "Waiting to start task {}",
}


async def _tasks_in_motion(
    session: AsyncSession,
    project_id: str,
    build_ids: Sequence[str],
    states: Dict[str, Tuple[str, str]],
) -> Dict[str, List[Tuple[str, str]]]:
    """build id -> `(motion, display id)` of each of its unfinished tasks, in creation order, for
    the running builds in *build_ids*. *states* are `landing_queue.landing_states`' answer for the
    builds' tasks: a task on its way to main is checking, held or landing by its landing; one whose
    own checks are running (a `TaskCheckRun` still `running`) is checking; completed or under
    review, reviewing; with a run bound to it, building; otherwise waiting to start."""
    from .db.models import TaskCheckRun

    if not build_ids:
        return {}
    tasks = (
        await session.execute(
            select(Task.id, Task.build_id, Task.status, Task.readable_id)
            .where(Task.build_id.in_(list(build_ids)))
            .order_by(Task.created_at, Task.id)
        )
    ).all()
    ids = [row[0] for row in tasks]
    if not ids:
        return {}
    running = set(
        (
            await session.execute(
                select(Run.task_id).where(
                    Run.project_id == project_id, Run.status == "running", Run.task_id.in_(ids)
                )
            )
        ).scalars()
    )
    checking = set(
        (
            await session.execute(
                select(TaskCheckRun.task_id).where(
                    TaskCheckRun.task_id.in_(ids), TaskCheckRun.state == "running"
                )
            )
        ).scalars()
    )
    found: Dict[str, List[Tuple[str, str]]] = {}
    for task_id, build_id, task_status, readable_id in tasks:
        landing = states.get(task_id, (None, ""))[0]
        if task_status == "approved":
            if landing in ("queued", "checking"):
                motion = "checking"
            elif landing in ("held", "landing"):
                motion = landing
            else:
                continue  # done, or did not land: not moving
        elif task_status == "rejected":
            continue
        elif task_id in checking:
            motion = "checking"
        elif task_status in ("completed", "under_review"):
            motion = "reviewing"
        elif task_id in running:
            motion = "building"
        else:
            motion = "waiting"
        found.setdefault(build_id, []).append((motion, readable_id or task_id))
    return found


def stage_words(
    build: Build,
    need: Optional[Dict[str, str]],
    asked: bool,
    moving: Sequence[Tuple[str, str]],
) -> str:
    """A few words on what *build* is doing now (`overview-at-a-glance...`, D8): waiting for the
    operator's answer, stalled, or the furthest-along unfinished task's stage ('Checking task 8');
    an ended build says it finished or stopped. *need* is `build_needs`' need of the build, *asked*
    whether a blocking question is waiting on its work, *moving* `_tasks_in_motion`'s entry."""
    if build.state == FINISHED:
        return "Finished"
    if build.state == STOPPED:
        return "Stopped"
    kind = (need or {}).get("kind")
    if asked or kind == "question":
        return "Waiting for your answer"
    if kind in ("stalled", "gave-up"):
        return "Stalled"
    if not moving:
        return "Finishing"
    best = max(range(len(moving)), key=lambda i: (_MOTION_RANK[moving[i][0]], -i))
    motion, name = moving[best]
    return _MOTION_WORDS[motion].format(name)


async def build_of_loop(session: AsyncSession, loop_id: Optional[str]) -> Optional[Build]:
    if not loop_id:
        return None
    return (await session.execute(select(Build).where(Build.loop_id == loop_id))).scalars().first()


async def build_of_task(session: AsyncSession, task: Task) -> Optional[Build]:
    if not task.build_id:
        return None
    return await session.get(Build, task.build_id)


async def spend(session: AsyncSession, build: Build) -> Tuple[int, int]:
    """`(micros, unpriced)`: what the build's runs cost, reported plus estimated (D6 of
    `spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate`), and how many of its turns
    carry neither figure (counted as zero). Runs bound to the build's tasks, and runs in the lead's
    build conversation. `spend_of` is the whole `spend` object."""
    tally = await spend_of(session, build)
    return tally.usd_micros or 0, tally.unpriced_turns


async def spend_of(session: AsyncSession, build: Build) -> Spend:
    """The build's spend by harness (`spend.Spend`), as `spend` sums it."""
    return (await spends(session, [build]))[build.id]


async def spends(session: AsyncSession, builds: List[Build]) -> Dict[str, Spend]:
    """`{build id: Spend}` for every build in *builds*, from two grouped reads however many builds
    there are (`spend`'s figures, batched)."""
    from sqlalchemy import or_

    result: Dict[str, Spend] = {b.id: Spend() for b in builds}
    if not builds:
        return result
    task_owner = dict(
        (
            await session.execute(
                select(Task.id, Task.build_id).where(Task.build_id.in_([b.id for b in builds]))
            )
        ).all()
    )
    lead_owner = {b.lead_conversation_id: b.id for b in builds if b.lead_conversation_id}
    where = []
    if task_owner:
        where.append(Run.task_id.in_(list(task_owner)))
    if lead_owner:
        where.append(Run.conversation_id.in_(list(lead_owner)))
    if not where:
        return result
    for row in (
        await session.execute(
            select(
                *grouped_columns(TurnUsage),
                Run.task_id.label("task_id"),
                Run.conversation_id.label("conversation_id"),
            )
            .select_from(TurnUsage)
            .join(Run, Run.id == TurnUsage.run_id)
            .where(Run.project_id.in_({b.project_id for b in builds}), or_(*where))
            .group_by(TurnUsage.runner, Run.task_id, Run.conversation_id)
        )
    ).all():
        owners = {task_owner.get(row.task_id), lead_owner.get(row.conversation_id)} - {None}
        for owner in owners:
            result[owner].add_group(row)
    return result


def cap_stop_reason(tally: Spend, cap_micros: int) -> str:
    """D6's wording: the spend, how much of it is estimated, and the unpriced turns counted as $0."""
    spent = tally.usd_micros or 0
    estimated = tally.estimated_micros
    mark = "≈" if tally.approximate else ""
    text = f"the build has spent {mark}${spent / MICROS:.2f}"
    if estimated:
        text += f" (≈${estimated / MICROS:.2f} of it estimated)"
    text += f" of its ${cap_micros / MICROS:.2f} cap; raise the cap to resume"
    if tally.unpriced_turns:
        text += f" ({tally.unpriced_turns} unpriced turns counted as $0)"
    return text


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


async def view(session: AsyncSession, build: Build) -> Dict[str, Any]:
    """The build as the document read and the app show it."""
    from .build_caught import caught_during

    tally = await spend_of(session, build)
    spent, unpriced = tally.usd_micros or 0, tally.unpriced_turns
    people = await people_of(session, build)
    caught = await caught_during(session, build)
    verdict = await may_hand_out(session, build) if build.state == FINISHED else None
    return {
        "id": build.id,
        # What its checks found, and what is left open because of it (F1110).
        "caught": caught,
        "open_fix_tasks": sorted(
            {c["fix_task"]["id"] for c in caught if c["fix_task"] and c["fix_task"]["open"]}
        ),
        "fix_held_reason": (verdict.stop_reason or verdict.wait_reason) if verdict else None,
        "chosen_by": CHOSEN_BY_OPERATOR,
        "state": build.state,
        "driver": build.driver,
        "level": build.level,
        "builder": people["builder"],
        "checker": people["checker"],
        "builders": list(build.builders or []),
        "reviewers": list(build.reviewers or []),
        "tasks": people["tasks"],
        "lead": build.lead,
        "budget_cap_usd": usd(build.budget_cap_usd_micros),
        "spent_usd": usd(spent),
        "unpriced_turns": unpriced,
        "spend": tally.view(),
        "window_start": _iso(build.window_start),
        "window_end": _iso(build.window_end),
        "landing": build.landing,
        "pull_request": pull_request_view(build, await project_pr_host(session, build.project_id)),
        "loop_id": build.loop_id,
        "stop_reason": build.stop_reason,
        "reopenings": list(build.reopenings or []),
        "created_at": _iso(build.created_at),
        "stopped_at": _iso(build.stopped_at),
    }


async def people_of(session: AsyncSession, build: Build) -> Dict[str, Any]:
    """Who *build* was given to: its default builder and checker, and each task's own builder and
    checker by key (`one-checker`). A build recorded before migration 0156 has no people of its own,
    so its tasks' recorded builders stand in, with no checker."""
    if isinstance(build.people, dict):
        return {
            "builder": build.people.get("builder"),
            "checker": build.people.get("checker"),
            "tasks": dict(build.people.get("tasks") or {}),
        }
    rows = (
        await session.execute(
            select(Task.spec_task_key, Task.builder).where(Task.build_id == build.id)
        )
    ).all()
    return {
        "builder": None,
        "checker": None,
        "tasks": {key: {"builder": builder, "checker": None} for key, builder in rows if key},
    }


def checker_of(build: Optional[Build], task: Task) -> Optional[Tuple[Optional[str], str]]:
    """The checker *build* gives *task* (`check-goes-to-its-checker`), and whose choice it is:
    `task` (the task's own) or `default` (the build's default checker, None where it has none).

    None where the build does not say: a build recorded before migration 0156, or a task that
    joined it after it started. The document's declaration then stands
    (`review_turn.resolve_declared_reviewer`)."""
    if build is None or not isinstance(build.people, dict):
        return None
    tasks = build.people.get("tasks") or {}
    key = task.spec_task_key or task.id
    if key not in tasks:
        return None
    own = _person((tasks.get(key) or {}).get("checker"))
    if own:
        return own, "task"
    return _person(build.people.get("checker")), "default"


def chosen_entry(build: Optional[Build], task: Task, role: str) -> Optional[Dict[str, Any]]:
    """The pool entry (`{runner_id, effort}`) the operator chose at Build for *task*'s *role*
    (`builder` or `checker`), or None where they chose none (`a-profile-runs-each-task-on-a-runner-
    and-model-chosen-from-its-pool`, FR-6). The first of FR-7's three sources; the launch path
    falls back to the document's recommendation, then the profile's default."""
    if build is None or not isinstance(build.people, dict):
        return None
    own = (build.people.get("tasks") or {}).get(task.spec_task_key or task.id) or {}
    entry = own.get(f"{role}_entry")
    if not isinstance(entry, dict) or not entry.get("runner_id"):
        return None
    return {"runner_id": entry["runner_id"], "effort": entry.get("effort") or None}


def recorded_checkers(build: Optional[Build], tasks: Iterable[Task]) -> Optional[Set[str]]:
    """Everybody *build* names to check *tasks*, or None where it does not say for one of them or
    there are none, so the document's declaration still stands there (`checker_of`)."""
    named: Set[str] = set()
    said = False
    for task in tasks:
        checker = checker_of(build, task)
        if checker is None:
            return None
        said = True
        if checker[0]:
            named.add(checker[0])
    return named if said else None


async def checkers_by_task(session: AsyncSession, tasks: Iterable[Task]) -> Dict[str, str]:
    """Each build task's checker by task id, where its build names one: what the board shows
    beside the builder (`hand-only-places-on-the-board`). One read per distinct build."""
    found: Dict[str, str] = {}
    by_build: Dict[str, Optional[Build]] = {}
    for task in tasks:
        if not task.build_id:
            continue
        if task.build_id not in by_build:
            by_build[task.build_id] = await session.get(Build, task.build_id)
        named = checker_of(by_build[task.build_id], task)
        if named is not None and named[0]:
            found[task.id] = named[0]
    return found


async def default_marks_by_task(
    session: AsyncSession, tasks: Iterable[Task]
) -> Dict[str, Dict[str, bool]]:
    """Which of a build task's people came by default, by task id (`added-task-people`): the board
    marks each 'by default'. The checker is the build's default where no one named one for the
    task; the builder only where a task added mid-build took the build's."""
    found: Dict[str, Dict[str, bool]] = {}
    by_build: Dict[str, Optional[Build]] = {}
    for task in tasks:
        if not task.build_id:
            continue
        if task.build_id not in by_build:
            by_build[task.build_id] = await session.get(Build, task.build_id)
        build = by_build[task.build_id]
        named = checker_of(build, task)
        entry = ((build.people or {}).get("tasks") or {}).get(task.spec_task_key or task.id) or {}
        found[task.id] = {
            "builder": bool(entry.get("builder_default")),
            "checker": bool(named is not None and named[0] and named[1] == "default"),
        }
    return found


def not_open_reason(task: Task, role: str, name: str) -> str:
    """Why a build's task waits for a *role* (`builder`, `checker`) who is not an open agent
    (`flow-gives-task-to-its-builder`, `check-goes-to-its-checker`): it is held, never handed to
    somebody else, so a broken plan shows instead of being quietly substituted."""
    what = "its work" if role == "builder" else "its check"
    return (
        f"{task.display_id}'s {role} {name} is not an open agent of this project, so {what} is held and "
        f"given to nobody else. Add or unarchive {name}, or stop the build and start it again "
        f"naming an agent who is."
    )


# --- the build in the spec document (`choices-in-the-spec`, `build-end-shown`) -------------------

#: Who made the choices a document's `hub.builds` records: the operator, at Build. The author's
#: recommendation is the payload's `delivery`, which a build never edits.
CHOSEN_BY_OPERATOR = "operator"

#: Said beside the builds wherever an agent reads them, so the two are never taken for each other.
OPERATOR_NOTE = (
    "The operator's choices when they pressed Build, recorded by the Hub. They are the decision; "
    "the document's `delivery` is the author's recommendation and may differ."
)


async def document_entry(session: AsyncSession, build: Build) -> Dict[str, Any]:
    """*build* as the spec document carries it: every choice the operator made, labelled as theirs,
    and when it started and ended. No spend: the tracked file must not change on every turn."""
    people = await people_of(session, build)
    reopened = {"reopenings": list(build.reopenings)} if build.reopenings else {}
    return {
        **reopened,
        "id": build.id,
        "chosen_by": CHOSEN_BY_OPERATOR,
        "state": build.state,
        "driver": build.driver,
        "level": build.level,
        "builder": people["builder"],
        "checker": people["checker"],
        "builders": list(build.builders or []),
        "checkers": list(build.reviewers or []),
        "tasks": people["tasks"],
        "lead": build.lead,
        "budget_cap_usd": usd(build.budget_cap_usd_micros),
        "window_start": _iso(build.window_start),
        "window_end": _iso(build.window_end),
        "landing": build.landing,
        "pull_request": pull_request_view(build, await project_pr_host(session, build.project_id)),
        "started_at": _iso(build.created_at),
        "ended_at": _iso(build.stopped_at) if build.state != RUNNING else None,
        "stop_reason": build.stop_reason,
    }


async def document_builds(session: AsyncSession, document_id: str) -> List[Dict[str, Any]]:
    """The builds a document carries (FR-6): the running build, if any, then the most recent
    ended one. Older ended builds stay on their build record only."""
    rows = await builds_of(session, document_id)
    running = next((row for row in rows if row.state == RUNNING), None)
    ended = next((row for row in rows if row.state != RUNNING), None)
    return [await document_entry(session, row) for row in (running, ended) if row is not None]


def split_builds(entries: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """The document's builds as an agent reads them: `running` and `last_ended`, apart from
    `delivery`, with the note saying whose choices they are (`agents-read-the-build`)."""
    return {
        "running": next((e for e in entries if e.get("state") == RUNNING), None),
        "last_ended": next((e for e in entries if e.get("state") != RUNNING), None),
        "note": OPERATOR_NOTE,
    }


async def turn_lines(session: AsyncSession, task_id: Optional[str]) -> List[str]:
    """What a turn on one of a build's tasks is told about the build (`agents-read-the-build`):
    its driver and level, and that task's builder and checker, each the task's own or the build's
    default. Empty for a task outside any build."""
    task = await session.get(Task, task_id) if task_id else None
    build = await build_of_task(session, task) if task is not None else None
    if task is None or build is None:
        return []
    people = await people_of(session, build)
    own = people["tasks"].get(task.spec_task_key or task.id) or {}
    builder = own.get("builder") or people["builder"] or task.builder
    checker = own.get("checker") or people["checker"]
    state = "running" if build.state == RUNNING else f"{build.state}, no longer running"
    return [
        "### The build this task belongs to",
        f"- Build `{build.id}` ({state}), as the operator chose it when they pressed Build: "
        f"driver **{build.driver}**, level **{build.level}**. The document's `delivery` is the "
        "author's recommendation; where the two differ, this is the decision.",
        f"- `{task.display_id}`'s builder: **{builder or 'none named'}**; its checker: "
        f"**{checker or 'none named'}**.",
        "",
    ]


async def record_in_document(session: AsyncSession, document_id: str) -> None:
    """Write the document's builds into its stored file's Hub block (`hub.builds`).

    The build rows are the authority; the file carries a copy for whoever reads it, as it carries
    the phase. Called when a build starts, stops, resumes or finishes. The payload is not touched,
    so the approved content version does not move; the recorded digest follows the new bytes, so
    the Hub's own write is not mistaken for an edit made outside it. A file that cannot be written
    leaves the build as it is: it is logged, not raised. Announcing it is the caller's.
    """
    from . import spec_documents, spec_lifecycle
    from .project_workspace import ProjectWorkspaceError, resolve_project_workspace
    from .spec_manifest import SpecPathError

    document = await session.get(SpecDocument, document_id)
    if document is None:
        return
    try:
        workspace = await resolve_project_workspace(session, document.project_id)
        content = spec_documents.read_document(workspace, document.path)
        stored = spec_documents.parse_stored(content)
        if stored is None:
            return
        hub = dict(spec_documents.parse_hub(content))
        entries = await document_builds(session, document_id)
        if entries:
            hub[spec_documents.HUB_BUILDS] = entries
        else:
            hub.pop(spec_documents.HUB_BUILDS, None)
        rewritten = spec_documents.serialize(stored, hub)
        if rewritten != content:
            # A file already changed outside the Hub stays reported as changed: only a digest that
            # matched what the Hub last wrote follows this write.
            matched = spec_lifecycle.divergence(document, content) is None
            spec_documents.write_document(workspace, document.path, rewritten)
            if matched:
                document.content_digest = spec_lifecycle.digest(rewritten)
    except (ProjectWorkspaceError, SpecPathError, OSError):
        logger.warning(
            "could not write the builds of %s into its document", document_id, exc_info=True
        )


# --- starting ------------------------------------------------------------------------------------


@dataclass
class Settings:
    """What the operator chose, resolved against the recommendation (`spec.py`'s Build route)."""

    driver: str
    level: str
    builders: List[str]
    reviewers: List[str]
    lead: Optional[str]
    budget_cap_usd_micros: Optional[int]
    window_start: Optional[datetime]
    window_end: Optional[datetime]
    landing: str
    task_builders: Dict[str, str]
    #: The default builder and checker the operator chose (`one-checker`); None takes the
    #: document's (`spec_payload.default_builder`, `default_checker`).
    builder: Optional[str] = None
    checker: Optional[str] = None
    #: Each task's checker as the operator left it in the dialog, by task key; "" clears it.
    task_checkers: Dict[str, str] = field(default_factory=dict)
    #: The pool entry (`{runner_id, effort}`) the operator chose for each task's builder and
    #: checker, by task key (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-its-
    #: pool`, FR-6), each already checked against its agent's pool.
    task_builder_entries: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    task_checker_entries: Dict[str, Dict[str, Any]] = field(default_factory=dict)


#: Refused (409): a build landing directly where the remote's main does not accept direct pushes
#: (`local-and-github-main-stay-in-sync`, FR-5).
MAIN_PROTECTED = "main_protected"


def main_protection(root: Path, branch: str, setting: str = "auto") -> Optional[str]:
    """Why the project's pull-request host does not accept direct pushes to *branch*, or None where
    it does or cannot say (FR-5), as the host answers it (`PullRequestHost.main_protection`). A
    project with no remote a host recognises answers None: a push git refuses is classified there
    instead (D6). Blocking: runs the host's CLI, so call it off the event loop."""
    from . import pr_hosts

    selected = pr_hosts.select(root, setting)
    if isinstance(selected, pr_hosts.Problem):
        return None
    return selected.host.main_protection(root, selected.remote, branch)


def new_build(project_id: str, document_id: str, settings: Settings) -> Build:
    return Build(
        id=f"build-{short_id()}",
        project_id=project_id,
        document_id=document_id,
        state=RUNNING,
        driver=settings.driver,
        level=settings.level,
        builders=list(settings.builders),
        reviewers=list(settings.reviewers),
        lead=settings.lead,
        budget_cap_usd_micros=settings.budget_cap_usd_micros,
        window_start=settings.window_start,
        window_end=settings.window_end,
        landing=settings.landing,
        created_at=datetime.now(timezone.utc),
    )


async def open_agents(session: AsyncSession, project_id: str) -> set:
    from .db.models import Agent

    return set(
        (
            await session.execute(
                select(Agent.name).where(
                    Agent.project_id == project_id, Agent.lifecycle != "archived"
                )
            )
        )
        .scalars()
        .all()
    )


def _person(value: Optional[str]) -> Optional[str]:
    return (value or "").strip() or None


def _staff_added_task(
    task: Task, default_builder: Optional[str], checker: Optional[str]
) -> Dict[str, Any]:
    """A task added to a build keeps the builder it names (or the agent it was assigned to), else
    takes the build's default. Returns its entry in the build's people, which says which it was
    (`added-task-people`); a checker left empty there is the build's default (`checker_of`)."""
    named = _person(task.builder) or _person(task.assignee)
    entry: Dict[str, Any] = {"builder": named, "checker": _person(checker)}
    task.builder = named or default_builder
    if not named:
        entry["builder_default"] = True
    return entry


async def cover_tasks(
    session: AsyncSession,
    build: Build,
    tasks: Iterable[Task],
    declared: Dict[str, Optional[str]],
    chosen: Dict[str, str],
    *,
    declared_checkers: Optional[Dict[str, Optional[str]]] = None,
    chosen_checkers: Optional[Dict[str, str]] = None,
    default_builder: Optional[str] = None,
    default_checker: Optional[str] = None,
    preferred: Optional[Set[str]] = None,
    builder_entries: Optional[Dict[str, Dict[str, Any]]] = None,
    checker_entries: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, str]]:
    """Mark *tasks* as the build's, at its level, and apply each one's builder (FR-2, FR-3).

    *declared* is each task key's builder in the document; *chosen* the operator's choice in the
    Build dialog, which wins (an empty string clears it). A builder that is an open agent becomes
    the assignee of a task nobody holds yet; one that is not is kept on the task and returned as
    unresolved, and the task is left for the driver to hand out. Approval assigns nobody (slice C:
    approval is a plan), so this is the first place a builder is applied.

    Each task's checker is resolved the same way (*declared_checkers*, *chosen_checkers*), and the
    build records the people it was given (`Build.people`, `one-checker`): the defaults, and each
    task's own builder and checker, empty where the task takes the default, and the pool entry the
    operator chose for each (*builder_entries*, *checker_entries*; `builder_entry` and
    `checker_entry`, absent where none was chosen), which a task's runs launch with (FR-6, FR-7).
    """
    agents = await open_agents(session, build.project_id)
    declared_checkers = declared_checkers or {}
    chosen_checkers = chosen_checkers or {}
    unresolved: List[Dict[str, str]] = []
    people: Dict[str, Dict[str, Any]] = {}
    for task in tasks:
        task.build_id = build.id
        task.level = build.level
        key = task.spec_task_key or ""
        if not key:
            # Filed against the document rather than declared by it, as a follow-up waiting since a
            # stopped build is (`stopped-stays-stopped`): the dialog has no row for it, so it keeps
            # who it names and takes the defaults, as a task joining a running build does.
            people[task.id] = _staff_added_task(task, _person(default_builder), task.checker)
            if task.builder and task.builder not in agents:
                unresolved.append({"task": task.id, "builder": task.builder})
            elif task.builder and task.assignee is None and task.status in ("pending", "assigned"):
                task.assignee = task.builder
            continue
        builder = _person(chosen[key] if key in chosen else declared.get(key))
        checker = _person(
            chosen_checkers[key] if key in chosen_checkers else declared_checkers.get(key)
        )
        if key:
            people[key] = {"builder": builder, "checker": checker}
            # The document's word that this builder is a preference (F1112); the operator's own
            # choice in the dialog is not, so it stays required.
            if preferred and key in preferred and key not in chosen:
                people[key]["preferred"] = True
            for role, entries in (("builder", builder_entries), ("checker", checker_entries)):
                if entries and key in entries:
                    people[key][f"{role}_entry"] = dict(entries[key])
        task.builder = builder
        if builder is None:
            continue
        if builder not in agents:
            unresolved.append({"task": key, "builder": builder})
            continue
        if task.assignee is None and task.status in ("pending", "assigned"):
            task.assignee = builder
    build.people = {
        "builder": _person(default_builder),
        "checker": _person(default_checker),
        "tasks": people,
    }
    return unresolved


async def join_running_build(
    session: AsyncSession, task: Task, *, checker: Optional[str] = None
) -> None:
    """A task added while a build of its document runs joins that build (FR-2): re-approving a
    reopened document whose build still runs, the operator accepting an amendment that adds a task
    (`spec_amendments.accept_proposal`), or an agent creating a task against the document, adds it
    to that build's flow, and so to the build, at its level, with its declared builder applied as
    `cover_tasks` applies one.

    It takes the build's default builder and checker unless the addition names them (*checker* is
    the one it names; the task's `builder` the other), and the build's people record which it
    took by default, for the board to mark (`added-task-people`)."""
    if task.build_id or not task.spec_document_id:
        return
    build = await running_build(session, task.spec_document_id)
    if build is None:
        return
    task.build_id = build.id
    task.level = build.level
    if task.loop_id is None:
        task.loop_id = build.loop_id
    if isinstance(build.people, dict):
        people = dict(build.people)
        tasks_map = dict(people.get("tasks") or {})
        entry = _staff_added_task(task, _person(people.get("builder")), checker)
        tasks_map.setdefault(task.spec_task_key or task.id, entry)
        people["tasks"] = tasks_map
        build.people = people
    if (
        task.builder
        and task.assignee is None
        and task.status in ("pending", "assigned")
        and task.builder in await open_agents(session, build.project_id)
    ):
        task.assignee = task.builder


# --- a follow-up on a finished build (`follow-up-reopens-a-finished-build`) ------------------------


def _ago(since: datetime, at: datetime) -> str:
    """How long before *at* a build finished, in the words the warning uses."""
    seconds = max(0, int((at - since).total_seconds()))
    days, hours, minutes = seconds // 86400, seconds // 3600, seconds // 60
    if days >= 2:
        return f"{days} days"
    if hours >= 1:
        return f"{hours} hour{'' if hours == 1 else 's'}"
    return f"{minutes} minute{'' if minutes == 1 else 's'}"


def _filed(task: Task, filer: Optional[str]) -> Dict[str, Any]:
    return {
        "id": task.id,
        "display_id": task.display_id,
        "title": task.title,
        "filer": filer or "the operator",
    }


async def own_checker_refusal(
    session: AsyncSession,
    document_id: Optional[str],
    *,
    builder: Optional[str],
    assignee: Optional[str],
    checker: Optional[str],
    project_id: Optional[str] = None,
) -> Optional[str]:
    """Why a task being filed would have its builder check its own work, or None.

    Compared by profile (FR-9): a builder and checker that resolve to one profile -- one of them
    folded into the other, or both into a third -- are the same checker of the same work.

    The check would never run: the reviewer ladder excludes the author and will not substitute for
    a named checker (`scheduler.resolve_reviewer`, rung 1b). The build's defaults count only where
    the task will take them, on a build it joins now; the next Build's are not known yet."""
    named_builder = _person(builder) or _person(assignee)
    named_checker = _person(checker)
    default_builder, default_checker = None, None
    document = await session.get(SpecDocument, document_id) if document_id else None
    if document is not None and document.phase != "archived":
        rows = await builds_of(session, document.id)
        latest = rows[0] if rows else None
        joins = latest is not None and (
            latest.state == RUNNING or (latest.state == FINISHED and document.phase == "approved")
        )
        if joins and isinstance(latest.people, dict):
            default_builder = _person(latest.people.get("builder"))
            default_checker = _person(latest.people.get("checker"))
    who_builds = named_builder or default_builder
    who_checks = named_checker or default_checker
    if not who_builds or not who_checks:
        return None
    if who_builds != who_checks:
        from .agent_profiles import counts_as, shared_profile

        project_id = project_id or (document.project_id if document is not None else None)
        profile = (
            await shared_profile(session, project_id, who_builds, who_checks)
            if project_id
            else None
        )
        if profile is None:
            return None
        return (
            f"This task would have profile {profile!r} both build it and check it, and nobody "
            f"checks their own work: {counts_as(who_builds, who_checks, profile)}. Its builder "
            f"{who_builds} is {'named' if named_builder else 'the build default'} and its checker "
            f"{who_checks} is {'named' if named_checker else 'the build default'}. Name a builder "
            f"and checker of different profiles."
        )
    return (
        f"This task would have {who_builds} both build it and check it, and nobody checks their own "
        f"work: its builder is {'named' if named_builder else 'the build default'} and its checker "
        f"is {'named' if named_checker else 'the build default'}. Name a different builder or checker."
    )


@dataclass
class FollowUp:
    """What filing a task against a document did to its build, for the task route."""

    #: Said to whoever filed it; None where the task simply joined or there is no build to speak of.
    note: Optional[str] = None
    #: The build this filing reopened, which the route gives a flow once the task is flushed.
    reopened: Optional[Build] = None


def _waits(reason: str, *, next_build: bool) -> FollowUp:
    then = "It waits on the board with no build"
    then += "; the operator's next Build takes it in." if next_build else "."
    return FollowUp(note=f"Nothing was started for this task: {reason}. {then}")


async def follow_up(
    session: AsyncSession, task: Task, *, filer: Optional[str], checker: Optional[str] = None
) -> FollowUp:
    """A task filed against a document, by the state of its latest build.

    Running: it joins. Finished: it reopens that build, whenever it finished, at the same level,
    landing and cap (those columns are not touched), and joins. A window that has closed does not
    come along, or the first firing would stop the build it just reopened. Stopped, or a document no
    longer approved: nothing restarts, the task stays out of any build and the filer is told why. A
    stop is a decision; a finish is only the absence of work.
    """
    document = await session.get(SpecDocument, task.spec_document_id)
    rows = await builds_of(session, task.spec_document_id)
    if document is None or task.build_id:
        return FollowUp()
    if document.phase == "archived":
        return _waits("this spec is archived, so nothing builds it", next_build=False)
    if not rows:
        return FollowUp()
    latest = rows[0]
    if document.phase != "approved" and latest.state != RUNNING:
        return _waits(
            f"this spec is {document.phase}, so its build does not reopen", next_build=True
        )
    if latest.state == STOPPED:
        return _waits(
            f"build {latest.id} of this spec was stopped ({latest.stop_reason or 'no reason given'}), "
            "and a stopped build stays stopped",
            next_build=True,
        )
    finished_at = await _reopen(session, latest) if latest.state == FINISHED else None
    if finished_at is None:
        # Running, or another filing reopened it between the read and this write: this one joins.
        await join_running_build(session, task, checker=checker)
        _name_on_open_warning(latest, task, filer)
        return FollowUp()
    at = now()
    ago = _ago(finished_at, at)
    window_end = _aware(latest.window_end)
    closed_window = window_end if window_end is not None and at >= window_end else None
    if closed_window is not None:
        latest.window_end = None
    await join_running_build(session, task, checker=checker)
    latest.reopenings = [
        *(latest.reopenings or []),
        {
            "at": at.isoformat(),
            "finished_at": _iso(finished_at),
            "finished_ago": ago,
            "closed_window": _iso(closed_window),
            "tasks": [_filed(task, filer)],
            "dismissed_at": None,
            "cleared_at": None,
        },
    ]
    await record_in_document(session, document.id)
    defer_broadcast(
        session, latest.project_id, "build_updated", {"id": latest.id, "state": RUNNING}
    )
    defer_broadcast(session, latest.project_id, "spec_updated", {"path": document.path})
    note = (
        f"Build {latest.id} of this spec had finished {ago} ago; this task reopened it. The "
        "operator is warned on the Overview screen and can stop it there."
    )
    if closed_window is not None:
        note += f" Its window had closed at {_iso(closed_window)}, so it now runs with no end time."
    verdict = await may_hand_out(session, latest, at)
    held = verdict.stop_reason or verdict.wait_reason
    if held:
        # The cap is kept, so one already spent stops the build at its first firing: said now, since
        # nothing tells the filer later.
        note += f" Its task will not start yet: {held}."
    return FollowUp(note=note, reopened=latest)


async def _reopen(session: AsyncSession, build: Build) -> Optional[datetime]:
    """Move a finished *build* back to running in one conditional write, so that simultaneous
    filings reopen it once. Returns when it had finished, or None if this write did not move it."""
    finished_at = _aware(build.stopped_at or build.created_at)
    moved = await session.execute(
        update(Build)
        .where(Build.id == build.id, Build.state == FINISHED)
        .values(state=RUNNING, stopped_at=None, stop_reason=None)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(build)
    return finished_at if moved.rowcount else None


def _name_on_open_warning(build: Build, task: Task, filer: Optional[str]) -> None:
    """A task joining a build whose reopening is still being warned about is named on that warning:
    two follow-ups filed together show one warning naming both (`one-driver-still-holds`)."""
    if open_warning(build) is None or task.build_id != build.id:
        return
    last = build.reopenings[-1]
    build.reopenings = [
        *build.reopenings[:-1],
        {**last, "tasks": [*last["tasks"], _filed(task, filer)]},
    ]


def open_warning(build: Build) -> Optional[Dict[str, Any]]:
    """The reopening *build* is still warning about: its last, undismissed, while it runs."""
    rows = build.reopenings or []
    if build.state != RUNNING or not rows:
        return None
    last = rows[-1]
    return None if last.get("dismissed_at") or last.get("cleared_at") else last


def _clear_warning(build: Build) -> None:
    """The build ended, so its warning has: resuming it later does not bring the warning back."""
    rows = build.reopenings or []
    if rows and not rows[-1].get("dismissed_at") and not rows[-1].get("cleared_at"):
        build.reopenings = [*rows[:-1], {**rows[-1], "cleared_at": now().isoformat()}]


def dismiss_warning(build: Build) -> bool:
    """The operator dismissed *build*'s warning; the build goes on. False if none stands."""
    if open_warning(build) is None:
        return False
    rows = build.reopenings
    build.reopenings = [*rows[:-1], {**rows[-1], "dismissed_at": now().isoformat()}]
    return True


async def reopening_warnings(session: AsyncSession, project_id: str) -> List[Dict[str, Any]]:
    """Every reopening warning that stands in the project, newest first (`reopening-warns`)."""
    rows = (
        await session.execute(
            select(Build, SpecDocument)
            .join(SpecDocument, SpecDocument.id == Build.document_id)
            .where(Build.project_id == project_id, Build.state == RUNNING)
        )
    ).all()
    warnings = []
    for build, document in rows:
        warning = open_warning(build)
        if warning is not None:
            warnings.append(
                {
                    "build_id": build.id,
                    "document_id": document.id,
                    "path": document.path,
                    "title": document.title or document.path,
                    "reopened_at": warning["at"],
                    "finished_at": warning["finished_at"],
                    "finished_ago": warning["finished_ago"],
                    "tasks": warning["tasks"],
                }
            )
    return sorted(warnings, key=lambda row: row["reopened_at"], reverse=True)


async def retire_previous_loops(session: AsyncSession, document_id: str, by_build: str) -> None:
    """Free the document for a new build's loop: a loop an earlier, no longer running build owned
    is ended (if it was not) and archived. A loop no build owns is left as it is."""
    from .loop_ending import end_loop

    now = datetime.now(timezone.utc)
    previous = (
        (
            await session.execute(
                select(Build).where(
                    Build.document_id == document_id,
                    Build.state != RUNNING,
                    Build.loop_id.isnot(None),
                )
            )
        )
        .scalars()
        .all()
    )
    for build in previous:
        loop = await session.get(Loop, build.loop_id)
        if loop is None or loop.archived_at is not None:
            continue
        job = await session.get(AIJob, loop.job_id)
        if job is not None:
            end_loop(job, loop, reason=f"replaced by build {by_build}", when=now, completed=False)
        loop.archived_at = now


# --- who may move what (inputs to `decide_move`) -------------------------------------------------


async def builder_of(session: AsyncSession, task: Task) -> Optional[str]:
    """The agent that built *task*: the one recorded as completing it, else its assignee."""
    from .task_transition_service import agent_that_completed

    return await agent_that_completed(session, task.id) or task.assignee


async def fast_approval_refusal(session: AsyncSession, task: Task, actor) -> Optional[str]:
    """Why *actor* may not take *task* from `completed` straight to `approved`, or None when it may.

    The edge exists only at Fast (design D4), and only for the task's builder, its build's lead and
    the operator. A task at another level, or outside any build, is refused naming that, so the
    refusal tells an agent where approval goes instead.
    """
    level = task.level if task.build_id else None
    if level != FAST:
        where = f"at level {level}" if level else "outside any build"
        return (
            f"Cannot move task {task.id} from 'completed' to 'approved': it is built {where}, "
            "where completed work is approved only after review. Take it into review "
            "(under_review) first; only a Fast build's builder or lead approves from completed."
        )
    if actor.is_operator:
        return None
    builder = await builder_of(session, task)
    build = await build_of_task(session, task)
    lead = build.lead if build is not None else None
    if actor.agent and actor.agent in {builder, lead}:
        return None
    return (
        f"Cannot move task {task.id} from 'completed' to 'approved': at Fast only its builder "
        f"({builder or 'nobody recorded'}), its build's lead ({lead or 'none'}) or the operator "
        "approves it from completed. Any other agent reviews it: take it into review first."
    )


# --- budget and window (FR-10) -------------------------------------------------------------------


@dataclass(frozen=True)
class HandOut:
    """May a flow or lead firing hand out a new turn now?"""

    allowed: bool
    #: Set when the build must stop (cap reached, window closed): the reason it records.
    stop_reason: Optional[str] = None
    #: Set when it must only wait (the window has not opened yet).
    wait_reason: Optional[str] = None


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def may_hand_out(
    session: AsyncSession, build: Build, at: Optional[datetime] = None
) -> HandOut:
    """Asked first by every flow and lead firing (design D7). Turns already running are never
    touched; this only says whether a new one may be handed out."""
    at = at or now()
    start, end = _aware(build.window_start), _aware(build.window_end)
    if start is not None and at < start:
        return HandOut(
            allowed=False, wait_reason=f"the build's window opens at {start.isoformat()}"
        )
    if end is not None and at >= end:
        return HandOut(
            allowed=False,
            stop_reason=f"the build's window closed at {end.isoformat()}; extend it to resume",
        )
    if build.budget_cap_usd_micros is not None:
        tally = await spend_of(session, build)
        if (tally.usd_micros or 0) >= build.budget_cap_usd_micros:
            return HandOut(
                allowed=False,
                stop_reason=cap_stop_reason(tally, build.budget_cap_usd_micros),
            )
    return HandOut(allowed=True)


#: The reason an operator's own Stop records: raising the cap or moving the window does not resume
#: a build the operator stopped.
STOPPED_BY_OPERATOR = "stopped by the operator"


async def stop(session: AsyncSession, build: Build, reason: str) -> Optional[AIJob]:
    """Stop *build*: no new turn is handed out, running ones finish. Its loop's job is paused (not
    ended), so raising the cap or extending the window resumes it. Returns the paused job, which
    the caller takes out of the live scheduler after its commit."""
    build.state = STOPPED
    build.stop_reason = reason
    build.stopped_at = now()
    _clear_warning(build)
    # The document shows it ended, with when (`build-end-shown`).
    await record_in_document(session, build.document_id)
    if not build.loop_id:
        return None
    loop = await session.get(Loop, build.loop_id)
    if loop is None or loop.ending_state is not None:
        return None
    job = await session.get(AIJob, loop.job_id)
    if job is None:
        return None
    job.enabled = False
    loop.stop_reason = f"build {build.id} stopped: {reason}"
    return job


async def resume(session: AsyncSession, build: Build) -> Optional[AIJob]:
    """Run a stopped build again (Raise cap, a later window): its loop's job is re-enabled.
    Returns that job, which the caller hands back to the scheduler after its commit."""
    build.state = RUNNING
    build.stop_reason = None
    build.stopped_at = None
    await record_in_document(session, build.document_id)
    if not build.loop_id:
        return None
    loop = await session.get(Loop, build.loop_id)
    if loop is None or loop.ending_state is not None or loop.archived_at is not None:
        return None
    job = await session.get(AIJob, loop.job_id)
    if job is None or job.archived_at is not None:
        return None
    job.enabled = True
    loop.stop_reason = None
    return job


async def notify_stopped(session: AsyncSession, build: Build, reason: str) -> None:
    """Tell the operator a build stopped (not a stall: nothing is wrong with the work)."""
    from .sse import sse_manager
    from .utils import persist_event

    payload = {"build_id": build.id, "document_id": build.document_id, "reason": reason}
    try:
        await persist_event(
            session, build.project_id, "build_stopped", payload, agent=None, severity="warn"
        )
        await sse_manager.broadcast(build.project_id, "build_stopped", payload)
    except Exception:  # noqa: BLE001 -- the stop stands whether or not it was announced
        logger.warning("could not announce that build %s stopped", build.id, exc_info=True)


async def unfinished(session: AsyncSession, build: Build) -> bool:
    """Whether *build* has a task that is not done or rejected: one still open, or one approved
    whose work has not landed (`work-is-done-when-it-has-landed-on-master-not-when-it-is-approved`,
    FR-3; `landing_queue.unlanded`)."""
    from . import landing_queue

    open_count = (
        await session.execute(
            select(func.count())
            .select_from(Task)
            .where(Task.build_id == build.id, Task.status.not_in(tuple(TERMINAL_STATUSES)))
        )
    ).scalar_one()
    if open_count:
        return True
    return bool(await landing_queue.unlanded(session, Task.build_id == build.id))


async def finish_if_done(session: AsyncSession, task: Task) -> None:
    """*task*'s build has finished once every one of its tasks is done or rejected: approved and
    landed, not merely approved (FR-3). Asked when a task closes and when a landing ends
    (`finish_landed`), so reaching done needs no step of its own (FR-2)."""
    if not task.build_id:
        return
    build = await session.get(Build, task.build_id)
    if build is not None:
        await finish_build_if_done(session, build)


async def finish_build_if_done(session: AsyncSession, build: Build) -> bool:
    """Mark a running *build* finished when it has nothing unfinished (`unfinished`); `True` when
    it did. A build with no task at all has not finished anything."""
    if build.state != RUNNING or await unfinished(session, build):
        return False
    has_tasks = (
        await session.execute(select(Task.id).where(Task.build_id == build.id).limit(1))
    ).first()
    if has_tasks is None:
        return False
    build.state = FINISHED
    build.stopped_at = datetime.now(timezone.utc)
    _clear_warning(build)
    defer_broadcast(session, build.project_id, "build_updated", {"id": build.id})
    # The flow outlives the build while its queue holds a task the build does not count: a fix
    # task the Hub filed carries the loop and no build (F1113). A later firing ends it.
    if not await loop_has_open_work(session, build):
        await end_loop_of(session, build)
    # The document shows it finished (`build-end-shown`).
    await record_in_document(session, build.document_id)
    # The page that shows this build reads it again and stops polling its figures.
    document = await session.get(SpecDocument, build.document_id)
    if document is not None:
        defer_broadcast(session, build.project_id, "spec_updated", {"path": document.path})
    return True


async def finish_landed(task_ids: Iterable[str]) -> None:
    """A landing ended for *task_ids*: each one's build finishes if that was its last work (FR-2:
    the landing is the last step, and nothing else is asked of anyone). Its own transaction, after
    the landing's; never raises, since the landing stands either way."""
    from .db.engine import async_session_factory

    ids = list(dict.fromkeys(task_ids))
    if not ids:
        return
    try:
        async with async_session_factory() as session:
            tasks = (await session.execute(select(Task).where(Task.id.in_(ids)))).scalars().all()
            from . import build_retrospective

            seen: Set[str] = set()
            documents: Set[str] = set()
            for task in tasks:
                # The document's retrospective fires once its last landing has landed.
                if task.spec_document_id and task.spec_document_id not in documents:
                    documents.add(task.spec_document_id)
                    await build_retrospective.fire_if_document_done(session, task)
                if not task.build_id or task.build_id in seen:
                    continue
                seen.add(task.build_id)
                await finish_if_done(session, task)
            await session.commit()
    except Exception:  # noqa: BLE001
        logger.warning("could not finish the builds of landed tasks %s", ids, exc_info=True)


async def reopen_if_unfinished(session: AsyncSession, build: Build) -> bool:
    """A build stored as finished under the old rule (every task approved) while an approved task
    of it has not landed is running again (FR-8): it shows in Running, and finishes when that
    landing lands. Its loop, if it ended, is left ended: a sent-back task is the operator's to
    restart. `True` when it reopened."""
    if build.state != FINISHED or not await unfinished(session, build):
        return False
    build.state = RUNNING
    build.stopped_at = None
    defer_broadcast(session, build.project_id, "build_updated", {"id": build.id})
    await record_in_document(session, build.document_id)
    return True


async def reopen_unfinished(project_id: Optional[str] = None) -> int:
    """`reopen_if_unfinished` for every finished build (of *project_id*, else every project): run
    when the Hub starts, so builds finished before done meant landed are evaluated once."""
    from .db.engine import async_session_factory

    async with async_session_factory() as session:
        query = select(Build).where(Build.state == FINISHED)
        if project_id is not None:
            query = query.where(Build.project_id == project_id)
        reopened = 0
        for build in (await session.execute(query)).scalars().all():
            if await reopen_if_unfinished(session, build):
                reopened += 1
                logger.warning("build %s reopened: an approved task of it has not landed", build.id)
        await session.commit()
    return reopened


async def loop_has_open_work(session: AsyncSession, build: Build) -> bool:
    """Whether *build*'s loop still has a task open, or one approved and not landed: the same
    "drained" a loop's own stop condition asks (F1080, FR-5)."""
    from . import landing_queue

    if not build.loop_id:
        return False
    query = (
        select(func.count())
        .select_from(Task)
        .where(Task.loop_id == build.loop_id, Task.status.not_in(tuple(TERMINAL_STATUSES)))
    )
    if (await session.execute(query)).scalar_one():
        return True
    return bool(await landing_queue.unlanded(session, Task.loop_id == build.loop_id))


async def end_loop_of(session: AsyncSession, build: Build) -> Optional[AIJob]:
    """End a finished build's loop as a drained queue ends one: `completed`, its job disabled.
    Without this the build's firing (which runs before the loop's own stop check) would tick a
    finished build's loop forever. Returns the job, for the live scheduler to drop; a loop that
    has already ended is left as it is."""
    from .loop_ending import QUEUE_DRAINED_REASON, end_loop

    if not build.loop_id:
        return None
    loop = await session.get(Loop, build.loop_id)
    if loop is None:
        return None
    job = await session.get(AIJob, loop.job_id)
    if job is None:
        return None
    end_loop(job, loop, reason=QUEUE_DRAINED_REASON, when=now(), completed=True)
    return job


# --- the lead (FR-5) -----------------------------------------------------------------------------


async def unread_brief(session: AsyncSession, build: Build) -> bool:
    """Whether the lead's previous brief is still waiting to be read."""
    if not build.lead_conversation_id:
        return False
    found = (
        await session.execute(
            select(InboundQueueEntry.id).where(
                InboundQueueEntry.conversation_id == build.lead_conversation_id,
                InboundQueueEntry.state == "queued",
            )
        )
    ).first()
    return found is not None


async def compose_brief(session: AsyncSession, build: Build, title: str) -> str:
    """What the lead is told: the open tasks and who holds them, the free builders, the level, the
    spend and the window."""
    from .scheduler import _agents_that_are_free

    tasks = (
        (
            await session.execute(
                select(Task).where(Task.build_id == build.id).order_by(Task.created_at, Task.id)
            )
        )
        .scalars()
        .all()
    )
    free = set(await _agents_that_are_free(session, build.project_id))
    builders = list(build.builders or [])
    reviewers = list(build.reviewers or [])
    tally = await spend_of(session, build)
    spent, unpriced = tally.usd_micros or 0, tally.unpriced_turns
    estimated = tally.estimated_micros
    cap = usd(build.budget_cap_usd_micros)
    lines = [
        f'You lead the build {build.id} of "{title}", at level {build.level}.',
        "Hand each task to its builder, and each completed task to its checker, with "
        "hand_out_task(task_id, agent, review). A task handed to anyone but its builder is "
        "recorded with who it went to. "
        + (
            "At Fast no check is handed out: you or the builder approve."
            if build.level == FAST
            else "A check goes only to the task's checker, where it names one."
        )
        + " You approve only under the level's rules.",
        "",
        "Open tasks:",
    ]
    open_tasks = [t for t in tasks if t.status not in TERMINAL_STATUSES]
    for task in open_tasks:
        holder = task.assignee or "nobody"
        # Each task's people, as the operator chose them (`lead-told-the-people`).
        named = checker_of(build, task)
        checker = named[0] if named is not None else None
        lines.append(
            f"- {task.display_id} [{task.status}] {task.title} (held by {holder}; builder "
            f"{task.builder or 'none named'}, checker {checker or 'none named'})"
        )
    if not open_tasks:
        lines.append("- none")
    pool = builders or sorted(free)
    lines += [
        "",
        f"Builders: {', '.join(builders) or 'any agent'}; free now: "
        f"{', '.join(name for name in pool if name in free) or 'none'}.",
        f"Reviewers: {', '.join(reviewers) or 'any agent but the builder'}.",
        f"Spend: {'≈' if tally.approximate else ''}${spent / MICROS:.2f}"
        + (f" (≈${estimated / MICROS:.2f} of it estimated)" if estimated else "")
        + (f" of ${cap:.2f}" if cap is not None else " (no cap)")
        + (f", {unpriced} unpriced turns" if unpriced else "")
        + ".",
        f"Window: {_iso(build.window_start) or 'now'} to {_iso(build.window_end) or 'open-ended'}.",
    ]
    return "\n".join(lines)


async def queue_brief(
    session: AsyncSession, build: Build, title: str, job_id: str
) -> Optional[str]:
    """Queue one brief to the lead's build conversation, unless the previous one is unread.
    Returns the entry id, or None when nothing was queued. The caller commits and then schedules
    the lead (`turn_scheduler.schedule_accepted`)."""
    from .conversations import name_conversation, new_conversation
    from .db.models import Conversation
    from .inbound_queue import new_entry

    if not build.lead or await unread_brief(session, build):
        return None
    conversation = None
    if build.lead_conversation_id:
        conversation = await session.get(Conversation, build.lead_conversation_id)
        if conversation is not None and conversation.lifecycle != "open":
            conversation = None
    if conversation is None:
        conversation = new_conversation(project_id=build.project_id, agent=build.lead, origin="job")
        name_conversation(conversation, f"Lead: {title}")
        session.add(conversation)
        await session.flush()
        build.lead_conversation_id = conversation.id
    entry = new_entry(
        project_id=build.project_id,
        agent=build.lead,
        origin_type="job",
        content=await compose_brief(session, build, title),
        hop_depth=0,
        job_id=job_id,
        conversation_id=conversation.id,
    )
    session.add(entry)
    return entry.id


class HandOutRefused(Exception):  # noqa: N818 -- "refused" is the outcome, not a fault
    def __init__(self, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


async def hand_out(
    session: AsyncSession,
    *,
    caller: str,
    project_id: str,
    task_id: str,
    agent: str,
    review: bool,
    run_id: Optional[str] = None,
) -> Tuple[Task, Build, str]:
    """The lead hands *task_id* to *agent*: to build it, or (*review*) to review it (FR-5, D6).

    Answered only for the lead of the task's running build (403 otherwise), and only for an agent
    in the build's pools (an empty pool means any open agent). Assigns the builder, and queues the
    chosen agent's turn bound to the task the way the operator's trigger does (`task_id` /
    `review_task_id`). Returns the task, its build and the queued entry's id; the caller commits
    and schedules the agent. Raises `HandOutRefused`.

    A pending task handed out moves to `assigned` as the lead's run (*run_id*), and its history
    row names who it went to and, where that is not its builder, who its builder is
    (`lead-told-the-people`). A check is refused at Fast, and to anyone but the task's checker
    where the build names one (`check-goes-to-its-checker`).
    """
    from .api.v1.agent_trigger import review_dispatch_refusal
    from .conversations import inherit_runtime_overrides, name_conversation, new_conversation
    from .inbound_queue import new_entry

    task = await session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        raise HandOutRefused(f"There is no task {task_id!r} in this project.", 404)
    build = await build_of_task(session, task)
    if build is None or build.state != RUNNING or build.driver != DRIVER_LEAD:
        raise HandOutRefused(
            f"Task {task_id} is not in a running lead-driven build, so nobody hands it out.", 403
        )
    if caller != build.lead:
        raise HandOutRefused(
            f"Only the lead of build {build.id} ({build.lead}) hands out its tasks; "
            f"{caller} is not its lead.",
            403,
        )
    pool = list(build.reviewers if review else build.builders) or None
    # The task's own people are its pool whatever the build-wide lists say (`flow-gives-task-to-
    # its-builder`, `check-goes-to-its-checker`).
    named = checker_of(build, task) if review else None
    own = (named[0] if named is not None else None) if review else task.builder
    if pool is not None and agent not in pool and agent != own:
        from . import agent_profiles

        folded = await agent_profiles.folded_refusal(session, project_id, agent)
        if folded:
            raise HandOutRefused(folded, 409)
        which = "reviewer pool" if review else "builders"
        raise HandOutRefused(
            f"{agent} is not among build {build.id}'s {which} ({', '.join(pool)}).", 409
        )
    if agent not in await open_agents(session, project_id):
        from . import agent_profiles

        folded = await agent_profiles.folded_refusal(session, project_id, agent)
        raise HandOutRefused(folded or f"{agent} is not an open agent of this project.", 409)
    if review:
        # The check follows the level and goes to the task's checker (`check-goes-to-its-checker`):
        # none at Fast, and only the checker the build names, where it names one.
        if build.level == FAST:
            raise HandOutRefused(
                f"Build {build.id} is at Fast, where no check is handed out: you or the builder "
                f"approve {task.id}.",
                409,
            )
        checker = own
        if checker and checker != agent:
            raise HandOutRefused(
                f"{task.id}'s check goes to its checker {checker}, not to {agent}."
                + (
                    ""
                    if checker in await open_agents(session, project_id)
                    else " " + not_open_reason(task, "checker", checker)
                ),
                409,
            )
        # The dispatch's own read-only refusals, the checks wait and the commit to review, asked
        # now so the lead is answered instead of a turn that never starts (as the mender's
        # hand-off does, `mender.hand_to_review`).
        from . import project_checks
        from .task_integration import review_target

        refusal = await review_dispatch_refusal(session, task, reviewer=agent)
        if refusal is not None:
            raise HandOutRefused(str(refusal[1]), refusal[0])
        wait = await project_checks.review_wait(session, task)
        if wait is not None:
            if wait.needs_a_run:
                project_checks.schedule(task.project_id, task.id)
            raise HandOutRefused(
                f"{task.id} cannot be handed to a reviewer yet: {wait.reason}.", 409
            )
        target = await review_target(session, task)
        if not target.resolved:
            raise HandOutRefused(str(target.refusal), 409)
    else:
        if task.status not in CLAIMABLE_STATUSES:
            raise HandOutRefused(
                f"Task {task_id} is {task.status}; only work not yet finished is handed to a "
                "builder. Hand a completed task out for review instead.",
                409,
            )
        if task.status == "in_progress" and task.assignee and task.assignee != agent:
            raise HandOutRefused(
                f"Task {task_id} is in progress with {task.assignee}; it is not handed to another "
                "agent mid-work.",
                409,
            )
        if task.status in ("pending", "assigned"):
            from .dependency_gate import evaluate as evaluate_dependencies

            gate = await evaluate_dependencies(session, task)
            if gate.refuses:
                raise HandOutRefused(
                    f"Task {task_id} waits for its prerequisites: {gate.to_dict()}", 409
                )
        task.assignee = agent
        if run_id and task.status == "pending":
            # Handed out is assigned, recorded as the lead's move, naming who it went to and,
            # where that is not the task's builder, who was (`lead-told-the-people`).
            from .task_transition_service import TransitionRefusedError, apply_transition
            from .task_transitions import run_actor

            note = f"handed by the lead {caller} to {agent}"
            if task.builder and task.builder != agent:
                note += f"; its named builder is {task.builder}"
            try:
                await apply_transition(
                    session, task, "assigned", run_actor(run_id, caller), note=note
                )
            except TransitionRefusedError as exc:
                raise HandOutRefused(str(exc), 409) from exc
    loop = await session.get(Loop, build.loop_id) if build.loop_id else None
    conversation = new_conversation(project_id=project_id, agent=agent, origin="job")
    from .scheduler import earlier_turns_on_task, job_conversation_title

    turn = await earlier_turns_on_task(session, task.id, review) + 1
    name_conversation(conversation, job_conversation_title("", agent, task, review, turn)[:120])
    session.add(conversation)
    await inherit_runtime_overrides(session, conversation)
    await session.flush()
    content = f"The lead ({caller}) hands you task {task.display_id}, {task.title!r}, to " + (
        "review: judge the finished work and move it on." if review else "build."
    )
    entry = new_entry(
        project_id=project_id,
        agent=agent,
        origin_type="job",
        content=content,
        hop_depth=0,
        job_id=(loop.job_id if loop is not None else None),
        conversation_id=conversation.id,
        task_id=None if review else task.id,
        review_task_id=task.id if review else None,
    )
    session.add(entry)
    return task, build, entry.id


def lead_pools(build: Build) -> Tuple[Sequence[str], Sequence[str]]:
    return list(build.builders or []), list(build.reviewers or [])
