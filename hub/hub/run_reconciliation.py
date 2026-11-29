"""Crash reconciliation on Hub start (task 3.8, design.md Decision 8).

A Hub restart — crash, deploy, manual bounce — leaves behind `Run` rows still marked
`"running"` whose owning process may or may not still exist; the restarted process has no
in-memory `PtySession` for any of them, only what's persisted (`pid`, `agent`, `project_id`).
Without this pass those rows stay `"running"` forever: the agent's status badge would show
"running" indefinitely, and `POST /agent/trigger`'s "already has a run in progress" guard
would permanently refuse new runs for that agent.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select

from . import bound_address
from .db.engine import async_session_factory
from .db.models import Agent, InboundQueueEntry, JobRun, Run, Runner
from .inbound_queue import abandoned_for_run, return_run_entries
from .permission_requests import expire_pending_for_run
from .provider_allowance import last_refusals
from .pty_runner import pid_alive
from .sse import sse_manager
from .usage_accounting import record_turn_usage
from .utils import persist_event

logger = logging.getLogger(__name__)


async def _runner_cli_for_agent(db, project_id: str, agent: str) -> Optional[str]:
    """Which CLI this agent's turns run on, or `None` if that can no longer be said.

    `Run` does not carry the runner, so a crashed run's is recovered from the agent's binding.
    That is the same answer for every case this reconciles except one an operator has to have
    caused deliberately — rebinding the agent between the crash and the restart — and `None` is
    honest for an agent since unbound or removed. The accounting outcome does not depend on it:
    `runner` is nullable, and an outcome recorded without a runner name is still an outcome.
    """
    row = await db.execute(
        select(Runner.cli)
        .select_from(Agent)
        .join(Runner, Runner.id == Agent.runner_id)
        .where(Agent.project_id == project_id, Agent.name == agent)
    )
    return row.scalars().first()


async def _queued_agents_in(db, project_ids: set[str]) -> set[tuple[str, str]]:
    """Every `(project_id, agent)` holding queued input in *project_ids* — the set
    `turn_scheduler.redrain_queued_agents` re-evaluates, for several projects at once."""
    if not project_ids:
        return set()
    rows = await db.execute(
        select(InboundQueueEntry.project_id, InboundQueueEntry.agent)
        .where(
            InboundQueueEntry.project_id.in_(project_ids),
            InboundQueueEntry.state == "queued",
        )
        .distinct()
    )
    return {(project_id, agent) for project_id, agent in rows.all()}


async def reconcile_interrupted_runs() -> int:
    """Mark every `Run` row still `"running"` whose process is no longer alive as
    `"interrupted"`, persisting and broadcasting a `run_interrupted` event for each.

    Returns the number of runs reconciled.
    """
    reconciled = await end_dead_runs()
    if reconciled:
        logger.warning(
            "Reconciled %d orphaned run(s) to status=interrupted on Hub start", reconciled
        )
    return reconciled


async def end_runs_this_hub_lost(now: Optional[datetime] = None) -> int:
    """End each run this Hub started, is no longer executing, and never recorded the end of.

    The same end a restart gives it (`end_dead_runs`), without waiting for one. A run's end is
    recorded inside its own turn, and that write can fail — on :8000 on 2026-11-29 a run's process
    exited at 12:16 while `database is locked`, its row stayed `running` for two hours, and its
    task could not be started again until the Hub restarted: the stall check reported it every
    sweep, and the mender's resets changed nothing because the task already read `assigned`.

    Dead means what the stall check's `dead_run` means (F1043): recorded running, absent from this
    process's registry (`run_liveness`), started before the grace a spawn needs to register. And
    narrower, because this one acts rather than reports: the row must carry this Hub's own
    instance id — another Hub's run, or a row that cannot say whose it is, is not this process's to
    end — and its process must not be alive, the test a restart applies.
    """
    from . import instance_identity
    from .run_liveness import live_run_ids
    from .stalls import DEAD_RUN_GRACE

    here = instance_identity.get()
    if not here:
        return 0
    now = now or datetime.now(timezone.utc)
    live = live_run_ids()
    async with async_session_factory() as db:
        rows = await db.execute(
            select(Run.id, Run.started_at).where(Run.status == "running", Run.instance_id == here)
        )
        lost = []
        for run_id, started in rows.all():
            if started is not None and started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            if run_id in live or started is None or started > now - DEAD_RUN_GRACE:
                continue
            lost.append(run_id)
    if not lost:
        return 0
    ended = await end_dead_runs(lost)
    if ended:
        logger.warning(
            "Ended %d run(s) this Hub was no longer executing, whose end was never recorded", ended
        )
    return ended


async def end_dead_runs(run_ids: Optional[list[str]] = None) -> int:
    """Mark each `"running"` row in *run_ids* (every one, when `None`) whose process is not alive
    as `"interrupted"`: its pending decisions expired, its usage accounted unavailable, its queued
    input returned, a `run_interrupted` event persisted and broadcast, and its project's queues
    re-drained. Returns how many it ended.

    The one definition of a dead run's end, for the restart (`reconcile_interrupted_runs`) and
    for the running Hub (`end_runs_this_hub_lost`).
    """
    reconciled = 0
    agents_to_schedule = set()
    divergences_to_evaluate: list[str] = []
    async with async_session_factory() as db:
        query = select(Run).where(Run.status == "running")
        if run_ids is not None:
            query = query.where(Run.id.in_(run_ids))
        result = await db.execute(query)
        for run in result.scalars().all():
            if run.pid is not None and pid_alive(run.pid):
                continue

            run.status = "interrupted"
            run.ended_at = datetime.now(timezone.utc)
            reconciled += 1
            # The restart case is the one this matters most for: a Hub bounced while an operator
            # decision was on screen leaves a row nobody will ever poll again, and without this
            # the card outlives not just its run but the Hub process that served it.
            await expire_pending_for_run(db, run.id)
            # `usage-accounting`: "exactly one accounting outcome for every Hub-owned run after
            # that run ends", and an unavailable one "MUST NOT represent missing values as zero".
            # This run has ended. Its tokens were spent — one of the three specimens that found
            # this had been streaming for thirteen minutes — and the process that could have read
            # the telemetry died with it, so `unavailable` is the true outcome, not absence.
            # Absence was worse than a wrong number: the aggregate reported `unavailable_turns: 0`,
            # which is a positive claim that nothing is unmeasured.
            await record_turn_usage(
                db,
                run_id=run.id,
                project_id=run.project_id,
                agent=run.agent,
                runner=await _runner_cli_for_agent(db, run.project_id, run.agent),
                sample=None,
            )
            returned_entry_ids = await return_run_entries(db, run.id)
            agents_to_schedule.add((run.project_id, run.agent))
            # A crash is a run boundary too, and a bound run that died holding its task is exactly
            # what the operator wants to know about. Deferred until after the commit below, so the
            # check reads the interrupted status rather than "running".
            #
            # Skipped when this run's input went back to the queue: the work is about to be handed
            # to a new run that will bind to the same task, so nothing has been dropped.
            if run.task_id and not returned_entry_ids:
                divergences_to_evaluate.append(run.id)

            # An entry the Hub has given up on is not coming back, so it is named separately
            # rather than folded into the returned set — those are the ids a later run will pick
            # up, and these are the ones nothing ever will.
            abandoned = await abandoned_for_run(db, run.id)
            payload = {
                "agent": run.agent,
                "run_id": run.id,
                "pid": run.pid,
                "returned_entry_ids": returned_entry_ids,
                "abandoned_entry_ids": [entry.id for entry in abandoned],
            }
            await persist_event(
                db,
                run.project_id,
                "run_interrupted",
                payload,
                agent=run.agent,
                severity="warn",
            )
            await sse_manager.broadcast(run.project_id, "run_interrupted", payload)

        if reconciled:
            await db.commit()
            # `agent-conversation-workspace`, *A run that has ended releases the queue behind it*:
            # every agent holding queued input in a project is re-evaluated when a run there ends,
            # not only the ended run's own. An agent parked on this run's task checkout is released
            # by nothing else once the interrupted agent's own entry has been withdrawn (F288).
            # Read after the commit, so the entries `return_run_entries` put back are counted.
            agents_to_schedule |= await _queued_agents_in(
                db, {project_id for project_id, _ in agents_to_schedule}
            )

    for diverged_run_id in divergences_to_evaluate:
        from .run_divergence import evaluate_run_end

        await evaluate_run_end(diverged_run_id)

    if reconciled:
        await schedule_or_defer(agents_to_schedule)
    return reconciled


#: Agents whose post-reconciliation re-drain could not run yet, keyed `(project_id, agent)`.
#: Drained once by `drain_deferred_schedules`, from the first request the Hub serves.
_deferred_schedules: set[tuple[str, str]] = set()


async def schedule_or_defer(agents: set[tuple[str, str]]) -> None:
    """Re-drain the reconciled agents now, or as soon as the Hub knows its own address.

    `reconcile_interrupted_runs` runs inside `lifespan()`, which is to say **before the Hub has
    served a single request** — so in native mode `bound_address` is still empty and every spawn
    this would attempt is refused for want of a callback address. Scheduling into that refusal was
    not merely useless: `schedule_agent` charged each one a delivery attempt, so restarting a Hub
    with a run in flight moved the operator's own message a third of the way to being withdrawn.

    The refusal is now `transient`, so nothing is charged for it — but a transient refusal records
    nothing and waits for a later tick, and there is no later tick on this path. This supplies one.
    """
    if bound_address.known():
        await _schedule_now(agents)
        return
    _deferred_schedules.update(agents)


def defer(agents: set[tuple[str, str]]) -> None:
    """Hand agents to the next request the Hub serves (F349: a retry that ran out of attempts)."""
    _deferred_schedules.update(agents)


async def _schedule_now(agents: set[tuple[str, str]]) -> None:
    from .turn_scheduler import schedule_accepted

    # `schedule_accepted`, not `schedule_agent`: the drain empties the set before its first
    # `await`, so a pair whose schedule raised was lost. A failed one now re-enters the retry.
    for project_id, agent in sorted(agents):
        await schedule_accepted(project_id, agent)


def has_deferred_schedules() -> bool:
    """Cheap enough to ask on every request, which is where it is asked."""
    return bool(_deferred_schedules)


async def drain_deferred_schedules() -> int:
    """Run the re-drain that Hub startup had to postpone. Returns how many agents it covered.

    Called from the address-observing middleware on the first request, which is the exact moment
    the postponed condition clears. Idempotent and self-emptying: the set is taken before the
    first `await`, so a burst of concurrent first requests cannot schedule the same agent twice.
    """
    global _deferred_schedules
    if not _deferred_schedules:
        return 0
    pending, _deferred_schedules = _deferred_schedules, set()
    logger.warning(
        "Draining %d deferred post-reconciliation schedule(s) now the Hub's address is known",
        len(pending),
    )
    await _schedule_now(pending)
    return len(pending)


async def _waits_on_a_refusal(db, conversation_id: str) -> bool:
    """Whether *conversation_id* has queued input for an agent the provider last refused (D10)."""
    pairs = (
        await db.execute(
            select(InboundQueueEntry.project_id, InboundQueueEntry.agent)
            .where(
                InboundQueueEntry.conversation_id == conversation_id,
                InboundQueueEntry.state == "queued",
            )
            .distinct()
        )
    ).all()
    for project_id, agent in pairs:
        if await last_refusals(db, project_id, agent):
            return True
    return False


async def reconcile_stale_job_runs() -> int:
    """Mark every `JobRun` row still `"in_progress"` whose firing has no live `Run` behind
    it as `"failed"` (task A4.5, design D13).

    `JobRun` and `Run` share no foreign key, only `conversation_id`
    (`db/models.py`'s own comment on `JobRun.conversation_id`), the same correlation
    `scheduler.py::finalize_job_run_for_conversation` uses on the normal end-of-turn path —
    this is that same correlation, run in the other direction (from a stuck `JobRun` to its
    `Run`) for the firings a crash meant that path never reached. Call this AFTER
    `reconcile_interrupted_runs()` in the same startup pass: a `Run` this restart just found
    dead has already been flipped to `"interrupted"` by the time this reads `Run.status`, so
    a plain `!= "running"` check is enough without re-deriving `pid_alive` here too.

    A `JobRun` can reach `"in_progress"` with no `Run` row ever created at all — not just one
    whose `Run` died — when the firing queued its entry but nothing ever spawned a process for
    it (an agent with no runner bound is the live example this was diagnosed against on the
    trial Hub: `job-0b490274`, agent `claude-1`, `runner_id` NULL). That firing is exactly as
    stuck as a crashed one and gets the same treatment here, not a narrower one.

    **Except a firing whose input waits on a refusal** (`a-spent-allowance-holds-the-queue`,
    D10). Its conversation has input queued for an agent whose provider's last word was a refusal
    on usage grounds, so the Hub has promised that delivery: by the wake if the reset is ahead, and
    by the start-up re-arm if it fell while the Hub was down. *"No live run behind this firing"*
    describes it exactly and would be false as a verdict. Keyed on the refusal, deliberately: a
    firing waiting for a runner to be bound waits on a repair the Hub cannot promise, so the rule
    above still stands for it.
    """
    reconciled = 0
    async with async_session_factory() as db:
        result = await db.execute(select(JobRun).where(JobRun.status == "in_progress"))
        for job_run in result.scalars().all():
            run = None
            if job_run.conversation_id is not None:
                run_result = await db.execute(
                    select(Run).where(Run.conversation_id == job_run.conversation_id)
                )
                run = run_result.scalars().first()
            if run is not None and run.status == "running":
                continue
            if job_run.conversation_id is not None and await _waits_on_a_refusal(
                db, job_run.conversation_id
            ):
                continue

            job_run.status = "failed"
            job_run.error_summary = "Reconciled on Hub start: no live run behind this firing"
            reconciled += 1

        if reconciled:
            await db.commit()

    if reconciled:
        logger.warning("Reconciled %d stale job run(s) to status=failed on Hub start", reconciled)
    return reconciled
