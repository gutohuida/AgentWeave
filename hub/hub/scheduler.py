"""APScheduler integration for AI Jobs in the Hub.

Runs inside the FastAPI lifespan, loads enabled jobs from DB,
and triggers agents when cron expressions match.
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, Iterable, Mapping, NamedTuple, Optional, Sequence, Set

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from . import (
    context_pack,
    dependency_gate,
    landing_queue,
    requirement_evidence,
    requirement_links,
    stalls,
    traces,
)
from .checkpoint_generation import format_notes, render_checkpoint
from .checkpoints import (
    checkpoint_by_task_author,
    latest_checkpoint_for_loop,
    pending_note_for_task,
)
from .conversations import (
    conversation_for_provider_session,
    inherit_runtime_overrides,
    name_conversation,
    new_conversation,
    sent_back_task_conversation,
    set_provider_session,
)
from .db.engine import async_session_factory
from .db.models import (
    JOB_RUN_ERROR_SUMMARY_CHARS,
    Agent,
    AIJob,
    Checkpoint,
    Conversation,
    InboundQueueEntry,
    JobRun,
    Loop,
    Message,
    Question,
    Run,
    Task,
    TaskTransition,
    fit_error_summary,
)
from .loop_ending import QUEUE_DRAINED_REASON, end_loop
from .provider_allowance import (
    agent_cli_holds,
    hold_busy_reason,
    hold_coalesce_reason,
    hold_on,
    provider_hold,
)
from .run_task_binding import (
    ATTENDING_REFUSED,
    TERMINAL_FOR_BINDING,
    TaskAttendance,
    task_attendance,
)
from .runner_events import redact_secrets
from .sse import sse_manager
from .task_transition_service import ORIGIN_ACTOR, ORIGIN_JOB, apply_transition
from .task_transitions import (
    CLAIMABLE_STATUSES,
    CURRENT_ITEM_STATUSES,
    REVIEWABLE_STATUSES,
    WITH_REVIEWER_STATUSES,
    operator,
)
from .task_transitions import Actor as TransitionActor
from .utils import persist_accepted_event, persist_event, short_id

if TYPE_CHECKING:
    from .requirement_gate import ApprovalHold
    from .turn_scheduler import ScheduleResult

logger = logging.getLogger(__name__)


async def earlier_turns_on_task(session: AsyncSession, task_id: str, is_review: bool) -> int:
    """How many flow or build conversations already worked (or reviewed) this task.

    Counted from the queue entries a flow firing or a build hand-out wrote for the task in the
    same role: a work turn carries `task_id`, a review turn `review_task_id`. Asked before the
    caller writes its own entry, so the answer is "turns before this one".
    """
    column = InboundQueueEntry.review_task_id if is_review else InboundQueueEntry.task_id
    count = await session.scalar(
        select(func.count(func.distinct(InboundQueueEntry.conversation_id))).where(
            InboundQueueEntry.origin_type == "job",
            column == task_id,
            InboundQueueEntry.conversation_id.is_not(None),
        )
    )
    return int(count or 0)


def job_conversation_title(
    job_name: str, agent: str, task: Optional[Task], is_review: bool, turn: int = 1
) -> str:
    """The name a job's firing gives its conversation.

    A plain job, or a loop firing with no task (the never-filled queue), is named after the job:
    it fires the same message repeatedly, and the job's name is what the operator recognises it by.

    A loop firing on a task is named for whose turn it is and which kind (F61, the operator's
    chosen fix): every flow conversation used to read "Ledger flow", eleven of them across three
    agents and two roles on one project, so a review could not be told from the work it reviewed.
    The job's name is left out of it: every row of a loop's conversation already carries the loop's
    marker, labelled with the job's name (`agent_chat` `ConversationLoop.label`), and a firing group
    names it once for all its rows, so repeating it would spend the width the title needs for what
    differs between them. The task's title goes last, where `title_from_message`'s truncation falls
    on it rather than on the agent or the role. A loop never resumes a conversation (design D4
    refuses `resume` on a loop), so each firing has its own and the role in its name cannot go
    stale.
    """
    if task is None:
        return job_name
    role = "review" if is_review else "work"
    return f"{agent} · {role} turn {turn}: {task.title}"


def _safe_error_summary(exc: Exception) -> str:
    """Redact by `runner_events`' rule, not a private copy of it (F119).

    This module carried its own regex, written before F31 narrowed the shared one and never
    moved with it — so a loop's `error_summary`, which is what the operator reads when a firing
    fails, still ate `mcp__agentweave__record_evidence` and every other long joined identifier
    the Hub composes, and (F118) every task id along with them. Two copies of one rule means the
    next repair lands in one of them; there is now one.
    """
    return str(redact_secrets(str(exc)))[:500]


# --- Cron day-field ambiguity (finding F1) ---------------------------------------------------
#
# A cron expression that restricts BOTH day-of-month and day-of-week has two incompatible
# readings, and this repository holds both of them at once. `JobScheduler.add_job` builds an
# APScheduler `CronTrigger`, which **ANDs** the two fields, so the job fires only on days that
# satisfy both. `_do_fire_job` recomputes `job.next_run` with croniter, which **ORs** them, the
# way Vixie cron and every crontab on the operator's machine do. Measured 2026-08-23 on
# `proj-18e5d4e0`: `0 0 15 * 5` was stored with `next_run` 2026-08-28 and actually fires
# 2027-05-15 — 260 days apart, with the *displayed* value the standard-correct one and the
# behaviour the deviation.
#
# `hub/ui/src/lib/cron.ts` already declines this shape in prose (`isAmbiguousDayPair`), so the
# product had already recognised the ambiguity and still stored it. This is the same rule moved
# to the write boundary: the expression cannot be saved, so no surface has to guess which reading
# it meant. Refusing is chosen over picking a reading because either choice silently reschedules
# jobs that already exist, and because two jobs say exactly what the operator meant.

_CRON_DAY_ALIASES = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}


def _cron_value(
    token: str, minimum: int, maximum: int, aliases: Optional[Dict[str, int]]
) -> Optional[int]:
    """One bound of a cron field — a number or a three-letter alias — or ``None`` if unreadable."""
    resolved = (aliases or {}).get(token.lower())
    if resolved is None:
        resolved = int(token) if token.isdigit() else None
    if resolved is None or resolved < minimum or resolved > maximum:
        return None
    return resolved


def _cron_field_values(
    raw: str,
    minimum: int,
    maximum: int,
    aliases: Optional[Dict[str, int]] = None,
) -> Optional[Set[int]]:
    """The set of values one standard cron field selects, or ``None`` if this grammar cannot say.

    Deliberately the same subset `hub/ui/src/lib/cron.ts`'s `parseField` accepts — lists, ranges
    and steps — and deliberately no more: `L`, `W`, `#`, `?` and `~` fail to parse here and yield
    ``None``. ``None`` means *undecided*, and every caller treats undecided as "do not refuse":
    croniter and APScheduler remain the authorities on whether an expression is valid at all, and
    a validator that guessed would reject working schedules.
    """
    if not raw or not re.fullmatch(r"[0-9A-Za-z*/,-]+", raw):
        return None

    values: Set[int] = set()
    for part in raw.split(","):
        segments = part.split("/")
        if len(segments) > 2:
            return None
        spec = segments[0]
        step = 1
        if len(segments) == 2:
            if not segments[1].isdigit():
                return None
            step = int(segments[1])
            if step < 1:
                return None

        if spec == "*":
            low, high = minimum, maximum
        else:
            bounds = spec.split("-")
            if len(bounds) > 2:
                return None
            low_value = _cron_value(bounds[0], minimum, maximum, aliases)
            if low_value is None:
                return None
            if len(bounds) == 1:
                low = low_value
                # `5/15` means "from 5 to the end of the range, every 15" — the reading both
                # crontab and APScheduler give it. A bare `5` is just the one value.
                high = low_value if len(segments) == 1 else maximum
            else:
                high_value = _cron_value(bounds[1], minimum, maximum, aliases)
                # A wrapping range (`22-2`) is read differently by different implementations, so
                # it is declined rather than guessed at.
                if high_value is None or high_value < low_value:
                    return None
                low, high = low_value, high_value

        for candidate in range(low, high + 1, step):
            values.add(candidate)

    return values or None


def cron_day_ambiguity_reason(cron: str) -> Optional[str]:
    """Why *cron* cannot be scheduled unambiguously, or ``None`` when it can.

    The single caller-facing entry point for the module comment above. Returns a sentence written
    for whoever typed the expression — operator or agent — naming both restricted fields and the
    remedy, because "invalid cron" alone would read as a typo in a string that is valid everywhere
    else.
    """
    fields = cron.strip().split()
    if len(fields) != 5:
        # `add_job` refuses anything but five fields outright, and croniter's own validation runs
        # first at both write sites; nothing is added by a second opinion here.
        return None

    day_of_month = _cron_field_values(fields[2], 1, 31)
    day_of_week = _cron_field_values(fields[4], 0, 7, _CRON_DAY_ALIASES)
    if day_of_month is None or day_of_week is None:
        return None
    if len(day_of_month) == 31:
        return None
    # Day-of-week accepts both 0 and 7 for Sunday, so eight accepted values are still seven days.
    if len({0 if v == 7 else v for v in day_of_week}) == 7:
        return None

    return (
        f"'{cron}' restricts both day-of-month ('{fields[2]}') and day-of-week ('{fields[4]}'), "
        "which has two incompatible meanings: standard cron fires when EITHER matches, this "
        "scheduler fires only when BOTH fall on the same day — for some expressions that is "
        "months apart. Leave one of the two as '*'. If you meant either day, create two jobs, "
        f"one with '{fields[2]}' as the day-of-month and one with '{fields[4]}' as the day-of-week."
    )


async def _loop_agent_busy_reason(
    session: AsyncSession, project_id: str, agent: str, facts: "Optional[FiringFacts]" = None
) -> Optional[str]:
    """Return why *agent*'s loop should not fire right now, or `None` if it should.

    **`loop-notices-and-reacts` design D4.** A loop's agent runs one turn at a time. Until this
    existed, a firing during a live turn claimed a task and queued a briefing anyway;
    `schedule_agent` then refused to *start* a second turn (`turn_scheduler.py`), one step too late
    to prevent the work. Measured: five firings during one turn produced five queued entries and
    five `JobRun`s, which the agent drains afterwards as five separate turns all briefed on the
    same task. Turning the cron up multiplies it, which is why five-minute polling could not be
    the default before this landed.

    Reads the same fact `schedule_agent` reads -- a `Run` for this agent in `running` -- so the two
    cannot disagree about whether the agent is busy. Deliberately *not* imported from
    `turn_scheduler`: that function takes the per-agent lock and starts a turn, which is the
    opposite of what a guard wants.

    **Scoped to loops by its caller**, not by this function, which only answers the question it is
    asked. A plain scheduled job firing while its agent is busy is not the same problem: its
    message is a standing instruction still true when the agent frees up, so queuing it is the
    inbound queue working as designed. A loop's briefing re-briefs the task it just claimed, and a
    second copy is stale before it is read.

    **A held agent is busy too** (`a-spent-allowance-holds-the-queue`, D6). After the provider
    refuses a turn on usage grounds, `schedule_agent` holds every autonomous input until the reset,
    and a loop briefing is autonomous input. So the hold is the second fact the two must agree on.
    """
    if facts is not None:
        # The same two facts, from the reads a board request already holds (`FiringFacts`).
        if agent in await facts.running_agents(project_id):
            return f"{agent} is already running a turn"
        hold = (await facts.holds(project_id)).get(agent)
        if hold is not None:
            return hold_busy_reason(agent, hold)
        return None

    from sqlalchemy import select

    running = await session.execute(
        select(Run.id)
        .where(Run.project_id == project_id, Run.agent == agent, Run.status == "running")
        .limit(1)
    )
    if running.scalar_one_or_none() is not None:
        return f"{agent} is already running a turn"
    hold = await provider_hold(session, project_id, agent)
    if hold is not None:
        return hold_busy_reason(agent, hold)
    return None


async def _agents_running_a_turn(session: AsyncSession, project_id: str) -> "Set[str]":
    """Every agent in this project with a `Run` in `running`.

    The set-valued form of the fact `_loop_agent_busy_reason` and `schedule_agent` both read, added
    for `loop-becomes-a-flow` design D12. A wide firing asks the question about several agents in
    one walk, and asking it one agent at a time would be one query per candidate; more importantly
    it would be a *third* place the question is asked, which is the drift shape this module's own
    comments record going wrong twice.
    """
    return set(
        (
            await session.execute(
                select(Run.agent).where(Run.project_id == project_id, Run.status == "running")
            )
        )
        .scalars()
        .all()
    )


async def _loop_has_open_task(
    session: AsyncSession, loop: Loop, facts: "Optional[FiringFacts]" = None
) -> bool:
    """Whether any task carrying *loop*'s id is in a non-terminal status.

    **This is the question that decides `DECISION_PROCEED_EMPTY`**: `_stall_reason_from_walk`
    answers `None` exactly when no such task exists, and `decide_firing` then proceeds empty,
    which briefs the job's own agent to fill the queue. Asked here with the same predicate so the
    busy guard and the walk cannot come to different answers about whether the queue is empty
    (`a-task-nothing-will-move-holds-nobody`, design D8).
    """
    if facts is not None:
        counts = await facts.status_counts(loop)
        return any(status not in TERMINAL_FOR_BINDING for status in counts)
    found = await session.execute(
        select(Task.id)
        .where(Task.loop_id == loop.id, Task.status.not_in(TERMINAL_FOR_BINDING))
        .limit(1)
    )
    return found.first() is not None


#: Which half of the busy guard's second condition held (`pressing-run-names-the-reason-that-held`,
#: design D1). Asked in this order; the answer names only the first that holds.
BUSY_EMPTY_QUEUE = "empty_queue"
BUSY_LOOP_SCOPE = "loop_scope"  # the loop declares no document: its work goes to one agent
BUSY_NO_FREE_AGENT = "no_free_agent"  # a flow whose pool is empty


class LoopBusyRefusal(NamedTuple):
    """`reason` is `_loop_agent_busy_reason`'s sentence, unchanged; `condition` is a `BUSY_*`."""

    reason: str
    condition: str


async def _loop_flow_busy_reason(
    session: AsyncSession, loop: Loop, agent: str, facts: "Optional[FiringFacts]" = None
) -> Optional[str]:
    """`_loop_flow_busy_refusal`'s sentence alone, for the callers that want only that."""
    refusal = await _loop_flow_busy_refusal(session, loop, agent, facts)
    return refusal.reason if refusal is not None else None


async def _loop_flow_busy_refusal(
    session: AsyncSession, loop: Loop, agent: str, facts: "Optional[FiringFacts]" = None
) -> Optional[LoopBusyRefusal]:
    """Why a firing should be refused outright, recording nothing — or `None` to proceed.

    **This is `_loop_agent_busy_reason` narrowed for a flow (design D12).** That guard refuses the
    whole firing when the *job's* agent is running, on the stated grounds that "a loop's agent runs
    one turn at a time". True of a loop; false of a flow, where `job.agent` is only D2's default.
    Left as it was, the moment a flow staffed its own job's agent, every tick for the length of
    that turn refused to staff any *other* free agent on any *other* independent task — so width
    was reachable only inside a tick that happened to find the job's agent idle, which is the one
    state a working flow is least often in.

    So the refusal needs the job's agent busy **and** nobody else could be staffed instead. That
    second half has two forms, and either refuses:

    - **No other agent is free.** The empty pool is the stand-in for "nobody could be staffed".
    - **The loop holds no open task** (`a-task-nothing-will-move-holds-nobody`, design D8, finding
      F372). Nobody can be staffed from an empty queue whoever is free, so a firing past this falls
      through to `DECISION_PROCEED_EMPTY`, which briefs the job's *own* agent to fill the queue --
      the busy one. Before this half, a loop whose agent was mid-turn queued one such briefing per
      firing wherever another agent was free. The other three decisions never queue for a running
      job agent, so *busy and empty* is precisely *this firing would queue input for the busy
      agent*.

    Where neither holds, the pool is `_agents_a_loop_may_staff`'s (design D1, D2) — a
    **documentless loop's pool is empty**, so this guard collapses to *busy, full stop*: the
    pre-D12 behaviour, restored (design D3, finding F128, closed by
    `a-loop-staffs-the-agent-it-names`). A single-agent project reached the same refusal before
    that change by the general rule, with no branch of its own, and still does. A flow's pool is
    the project's, unchanged, so this half is exactly as it was for a flow. A firing that proceeds
    past this and then resolves nobody falls into the ordinary stall path, which is the right place
    for it: something was staffable in principle and was not staffed, and that is a fact about the
    queue.
    """
    busy_reason = await _loop_agent_busy_reason(session, loop.project_id, agent, facts)
    if busy_reason is None:
        return None
    if loop.spec_document_id is not None and await _held_only_on_another_cli(
        session, loop, agent, facts
    ):
        return None
    if not await _loop_has_open_task(session, loop, facts):
        return LoopBusyRefusal(busy_reason, BUSY_EMPTY_QUEUE)
    if await _agents_a_loop_may_staff(session, loop, facts):
        return None
    # **Or an idle assignee could resume this loop's own task** (F1171). The pool above is for
    # fresh work, and it counts an agent holding a task in this loop as spoken for -- by this
    # loop, for the very task this firing would resume, so a send-back to an idle builder waited
    # for the job's agent to finish whatever it was doing. Flows only: a documentless loop's work
    # is its one agent's, so its guard stays *busy, full stop* (design D3).
    if loop.spec_document_id is not None and await _loop_task_an_idle_assignee_could_resume(
        session, loop, facts
    ):
        return None
    # The same predicate `_agents_a_loop_may_staff` uses for its own empty answer.
    condition = BUSY_LOOP_SCOPE if loop.spec_document_id is None else BUSY_NO_FREE_AGENT
    return LoopBusyRefusal(busy_reason, condition)


async def _held_only_on_another_cli(
    session: AsyncSession, loop: Loop, agent: str, facts: "Optional[FiringFacts]"
) -> bool:
    """Whether *agent* is busy only by a provider hold, and an open task of the flow *loop* would
    launch on a CLI it is not held on (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-
    its-pool`, FR-11). The guard's hold is on the default entry's CLI; a task whose builder entry is
    on another is still offered, and the walk asks each task (`FiringFacts.held_for`)."""
    facts = facts or FiringFacts(session)
    if agent in await facts.running_agents(loop.project_id):
        return False
    if agent not in await facts.holds(loop.project_id):
        return False
    for task in await facts.loop_candidates(loop):
        if not await facts.held_for(loop.project_id, agent, task):
            return True
    return False


#: Latest landing states of an approved task the Hub is still moving: checking or merging it, or a
#: pull request waiting to be merged (`pull_requests.PUSHED`).
LANDING_IN_FLIGHT = (landing_queue.QUEUED, landing_queue.CHECKING, landing_queue.LANDING, "pushed")


async def _approved_tasks_landing(
    session: AsyncSession, loop: Loop, states: "Optional[Sequence[str]]" = None
) -> int:
    """How many of *loop*'s approved tasks are not done (`landing_queue.unlanded`), or, given
    *states*, how many of those have their latest landing in one of *states*
    (`work-is-done-when-it-has-landed-on-master-not-when-it-is-approved`, FR-5; F1080).

    An approved task is terminal for the queue, but it is done only once its work is on main, and
    a landing batch can still send it back.
    """
    found = await landing_queue.unlanded(session, Task.loop_id == loop.id)
    return sum(1 for state, _ in found.values() if states is None or state in states)


async def _loop_stop_reason(session: AsyncSession, job: AIJob) -> Optional[str]:
    """Return why *job*'s loop should stop firing, or `None` if it should proceed.

    Only ever prevents a fire the scheduler was already about to make on its own cron or a manual
    trigger (design D4, `2026-08-16-many-named-loops`) — never creates a firing, never decides what
    happens next. A job with no `Loop` row is not a loop at all and always proceeds.
    """
    result = await session.execute(select(Loop).where(Loop.job_id == job.id))
    loop = result.scalars().first()
    if loop is None:
        return None
    now = datetime.now(timezone.utc)
    stop_at = loop.stop_at
    if stop_at is not None:
        # SQLite round-trips `DateTime(timezone=True)` as naive (same trap `agent_status.py`'s
        # `heartbeat_is_stale` already guards against) — compare against an aware `now` only after
        # restoring the UTC tzinfo SQLite dropped, not the raw column value.
        if stop_at.tzinfo is None:
            stop_at = stop_at.replace(tzinfo=timezone.utc)
        if now >= stop_at:
            return f"loop stop time reached ({stop_at.isoformat()})"
    if loop.stop_when_queue_empties:
        open_count = await session.scalar(
            select(func.count(Task.id)).where(
                Task.loop_id == loop.id, Task.status.not_in(TERMINAL_FOR_BINDING)
            )
        )
        if not open_count:
            # "Empty" means *drained*, not *never filled*. A loop is created before its work
            # exists — that is the order "shorter dev loops that keep developing" implies, and
            # arming this condition at creation would disable the loop on its first tick, before
            # it had ever run anything, permanently (`job.enabled = False` below).
            #
            # Derived from the task rows rather than a flag on `Loop`: a task that has reached a
            # terminal status still carries its `loop_id`, so the queue's whole history is already
            # recorded and a column saying the same thing would be a second copy that can drift.
            ever_count = await session.scalar(
                select(func.count(Task.id)).where(Task.loop_id == loop.id)
            )
            # **Drained means landed** (F1080; `work-is-done-when-it-has-landed-on-master-not-
            # when-it-is-approved`, FR-5). A flow that ended at its last approval left nobody to
            # resume the task when its landing batch sent it back, so the queue is not empty while
            # an approved task is not done (`landing_queue.unlanded`).
            if ever_count and not await _approved_tasks_landing(session, loop):
                return QUEUE_DRAINED_REASON
    return None


_LOOP_PENDING_REQUEST_REASON_CHARS = 300


async def _pending_loop_request(
    session: AsyncSession, job: AIJob, loop: Loop, exclude_run_id: str
) -> Optional[dict]:
    """What the loop's executor was waiting on when its queue drained (design D6).

    A loop job never resumes a conversation — task 8.1 refuses `session_mode="resume"` for one,
    for the entire lifetime of the job, not just at creation — so every firing, including the one
    that just discovered the empty queue, gets a brand-new, still-empty `Conversation`
    (`_do_fire_job` creates it before `_loop_stop_reason` runs, unconditionally). An unanswered
    `Question` this firing's OWN conversation could hold is therefore always none; "the firing's
    conversation" D6 names has to mean the most recent EARLIER firing's conversation — the one an
    `ask_user` call would actually have been asked in, if one was ever asked and never answered.
    Found via the most recent prior `JobRun` for this job that recorded one, excluding this firing
    itself (`exclude_run_id`).

    Checked before the `Message` case: an unanswered `ask_user` is a hard block on the run that
    asked it, closer to "the thing this loop was actually waiting on" than mail not yet delivered.
    D6 does not state a tiebreak when both exist.
    """
    prior_run_result = await session.execute(
        select(JobRun.conversation_id)
        .where(
            JobRun.job_id == job.id,
            JobRun.id != exclude_run_id,
            JobRun.conversation_id.is_not(None),
        )
        .order_by(JobRun.fired_at.desc())
        .limit(1)
    )
    prior_conversation_id = prior_run_result.scalar_one_or_none()
    if prior_conversation_id is not None:
        question_result = await session.execute(
            select(Question)
            .where(
                Question.conversation_id == prior_conversation_id,
                Question.answered == False,  # noqa: E712
            )
            .order_by(Question.created_at.desc())
        )
        question = question_result.scalars().first()
        if question is not None:
            reason = question.question
            if len(reason) > _LOOP_PENDING_REQUEST_REASON_CHARS:
                reason = reason[:_LOOP_PENDING_REQUEST_REASON_CHARS]
            return {
                "kind": "question",
                # A `Question` has no recipient field of its own — it is addressed to whichever
                # human is watching the operator UI, not to a named agent, so `to` stays null.
                "to": None,
                "reason": reason,
                "created_at": question.created_at.isoformat(),
            }

    # What the loop stopped without dealing with is inbound: mail addressed TO the agent the job
    # names, from anyone else (F556, decision F556-outstanding-message-direction). It used to look
    # for the job's agent writing to the loop's creating run's agent, which an operator-created
    # loop (no creating run) could never report and which the "creator is the job's agent" rule
    # would have turned into an agent's mail to itself. `recipient` is the Message model's own
    # field — the thing that decides whose inbox it lands in — not a conversation match; only the
    # Question half of D6's sentence carries the "in the firing's conversation" qualifier.
    #
    # Outstanding is read from the message's inbound entry, not `Message.read`, which nothing in
    # the product sets (F259): still queued, or delivered into a turn of the job's agent that has
    # not ended (it has the mail and has not answered). An uncorrelated `IN`, so a message counts
    # once however many entries name it; one with no entry will never arrive and is not outstanding.
    in_flight = (
        select(InboundQueueEntry.message_id)
        .outerjoin(Run, Run.id == InboundQueueEntry.delivered_in_run_id)
        .where(
            InboundQueueEntry.project_id == job.project_id,
            InboundQueueEntry.agent == job.agent,
            InboundQueueEntry.message_id.is_not(None),
            or_(
                InboundQueueEntry.state == "queued",
                and_(InboundQueueEntry.state == "delivered", Run.status == "running"),
            ),
        )
    )
    message_result = await session.execute(
        select(Message)
        .where(
            # Agent names repeat across projects; without this the newest pending mail between
            # two same-named agents anywhere on the instance became this loop's reason (F264).
            Message.project_id == job.project_id,
            Message.recipient == job.agent,
            Message.sender != job.agent,
            Message.id.in_(in_flight),
        )
        .order_by(Message.timestamp.desc())
    )
    message = message_result.scalars().first()
    if message is not None:
        reason = message.subject or message.content
        if len(reason) > _LOOP_PENDING_REQUEST_REASON_CHARS:
            reason = reason[:_LOOP_PENDING_REQUEST_REASON_CHARS]
        return {
            "kind": "message",
            "to": message.recipient,
            "reason": reason,
            "created_at": message.timestamp.isoformat(),
        }

    # The composer queues the operator's turn as an entry with no `Message` (F624), and it is the
    # operator's commonest door. Outstanding by the same rule as mail: still queued, or delivered
    # into a turn of the job's agent that has not ended.
    operator_result = await session.execute(
        select(InboundQueueEntry)
        .outerjoin(Run, Run.id == InboundQueueEntry.delivered_in_run_id)
        .where(
            InboundQueueEntry.project_id == job.project_id,
            InboundQueueEntry.agent == job.agent,
            InboundQueueEntry.origin_type == "operator",
            InboundQueueEntry.message_id.is_(None),
            or_(
                InboundQueueEntry.state == "queued",
                and_(InboundQueueEntry.state == "delivered", Run.status == "running"),
            ),
        )
        .order_by(InboundQueueEntry.sequence.desc())
    )
    operator_entry = operator_result.scalars().first()
    if operator_entry is not None:
        reason = operator_entry.content
        if len(reason) > _LOOP_PENDING_REQUEST_REASON_CHARS:
            reason = reason[:_LOOP_PENDING_REQUEST_REASON_CHARS]
        return {
            "kind": "operator",
            "to": operator_entry.agent,
            "reason": reason,
            "created_at": operator_entry.arrived_at.isoformat(),
        }

    return None


def _loop_queue_order() -> tuple:
    """How a loop's queue is ordered when picking the current item (design D3).

    An active task, most recently touched, beats an untouched pending one; among pending tasks the
    **highest priority**, then the **oldest**, wins. Shared with `api/v1/jobs.py`'s `_batch_loop_summaries` so the board and the
    firing cannot disagree about which item is current — they are the two halves of human-only
    check 13.1, and a shared helper is the only way that check means anything.

    `Task.updated` is deliberately scoped to non-pending rows. It used to apply to every candidate,
    which silently inverted the pending order: two untouched pending tasks have `updated` values as
    far apart as their creation times, so `updated.desc()` picked the *newest* and the
    `created_at.asc()` tiebreak below was never reached. Found on 2026-08-19 by driving 13.1
    against a live agent — the queue claimed BRAVO (newer) while ALPHA (older) sat pending.

    The unit test did not catch it because it inserted both tasks in one transaction with only
    `created_at` set, so their `updated` values tied exactly and the tiebreak did apply. Production
    creates tasks in separate requests, where they never tie. Both derivations shared the flaw, so
    the board and the firing agreed on the wrong task — two consistent wrong answers read as a
    match, which is how it survived review.
    """
    return (
        (Task.status != "pending").desc(),
        case((Task.status != "pending", Task.updated), else_=None).desc(),
        # Pending tasks by priority before age (`a-red-main-does-not-hold-the-night`, FR-7): a fix
        # task the Hub files mid-flow is `critical` and is staffed ahead of every other pending
        # task. Spec materialisation writes `medium` for every task, so a spec flow's own order is
        # unchanged. Non-pending rows tie here (their `updated` above already ordered them).
        case(
            (Task.status != "pending", 0),
            (Task.priority == "critical", 0),
            (Task.priority == "high", 1),
            (Task.priority == "low", 3),
            else_=2,
        ).asc(),
        Task.created_at.asc(),
    )


#: The statuses a loop's queue item can be in and still be the thing a firing works on.
#: Shared with `_batch_loop_summaries` (`api/v1/jobs.py`) so the board and the firing cannot
#: disagree about which item is current -- see `_loop_queue_order` for what happened the last time
#: they did.
#:
#: `assigned` is in this set as of 2026-08-19, by operator decision, and its absence was a
#: deadlock rather than an oversight. A firing claims a task by moving it `pending -> assigned`;
#: reaching `in_progress` needs the agent to call `update_task` itself, which it may simply not do.
#: With `assigned` excluded here, that task became invisible to every later firing -- while
#: `_loop_stop_reason` still counted it as open, because `TERMINAL_FOR_BINDING` is only
#: `("approved", "rejected")`. So the loop could neither claim it nor stop because of it, and fired
#: forever doing nothing. Demonstrated live on the trial Hub (`loop-33deddaf`: three firings,
#: nothing claimed, `stopped_at` still null) before this changed.
#:
#: The accepted cost is the mirror image: a task the agent genuinely cannot start is now re-claimed
#: every firing, so the loop repeats one item instead of spinning on none. That is the more visible
#: and more fixable of the two failures, which is why it was chosen.
#:
#: `revision_needed` joined on 2026-08-20, and its absence was the same shape of omission as
#: `assigned`'s: a reviewer who did everything right -- reviewed promptly and sent the work back --
#: left the loop unable to act on the outcome, because the status was in neither this tuple nor
#: `TERMINAL_FOR_BINDING`. `revision_needed -> in_progress` is `_BOTH` (`task_transitions.py`), so
#: the loop's own agent is exactly who should resume it. Two other status sets already agreed it is
#: live work -- `_ACTIVE_TASK_STATUSES` (`api/v1/agents.py`) and `_LIVE_TASK_STATUSES`
#: (`checkpoints.py`) -- and only this one dissented, which is what marks it as an oversight rather
#: than a policy. Resumed, not re-entered: like `assigned`, it is non-pending, so `_do_fire_job`
#: leaves its status alone and the agent takes it back to `in_progress` itself.
#:
#: `blocked` LEFT this tuple on 2026-08-21, and it is the one status here that moved outwards. The
#: three above were omissions -- work the loop's own agent could resume, invisible to the claim. This
#: is the opposite: `park_task_for_question` (`run_task_binding.py`) is the only way into `blocked`,
#: and `release_block_for_question` moves the task straight to `in_progress` the moment the question
#: is answered *or declined*. So a task sitting in `blocked` provably has an **unanswered** question,
#: and no agent this loop can fire is able to answer it -- the answer is what resumes the work, and
#: it arrives from a person. That puts it with `completed` and `under_review` in the stall gap:
#: someone else's turn.
#:
#: The test that separates it from `revision_needed`, which went the other way the day before, is
#: whether firing an agent makes progress *possible*. For `revision_needed` it does. For `blocked` it
#: cannot, and claiming it routed around the 2026-08-20 spin fix entirely: `_do_fire_job` consults
#: `_loop_stall_reason` only when the claim returned nothing, so a claimable `blocked` task meant an
#: agent spawned every tick against work that could not move -- while `_compose_loop_briefing` never
#: mentions `blocked_reason` or the open question, so that agent was handed a blocked task rendered
#: exactly like a fresh one. Reasoning and the second defect it caused:
#: `openspec/explorations/2026-08-21-which-band-blocked-belongs-to.md`.
CLAIMABLE_LOOP_TASK_STATUSES: tuple = tuple(sorted(CLAIMABLE_STATUSES))

#: The statuses that can be a loop's **current item** on the board. The claimable set plus
#: `blocked`, and the difference is not an oversight in either direction.
#:
#: **Fixed 2026-08-24. These were one constant, and that was a live defect.** `agent-loops` §85
#: says: *"WHEN a loop's queue holds a task that is in progress or blocked / THEN that task is the
#: loop's current item"*. When `blocked` left the claimable set on 2026-08-21 -- correctly, to stop
#: a firing spawning an agent every tick against work that cannot move -- `_batch_loop_summaries`
#: shared that constant for a different question and silently lost sight of blocked tasks with it.
#: A loop parked on an unanswered question then reported `queue: {blocked: 1}` and **no current
#: item**, so the surface that exists to say what a loop is waiting for said nothing was happening.
#: Reproduced before the fix; no test covered §85's blocked scenario, which is why it shipped.
#:
#: Two questions were sharing one answer: *may a firing claim this?* and *what is this loop
#: working on?* A blocked task is no to the first and yes to the second -- it is the loop's work,
#: and it is precisely what the operator needs to see. `loop-notices-and-reacts`' one-vocabulary
#: group exists for exactly this shape; this pair is the minimum correct split until it lands, and
#: should be derived from the bands rather than spelled out here once it does.
CURRENT_ITEM_TASK_STATUSES: tuple = tuple(sorted(CURRENT_ITEM_STATUSES))

#: The statuses a firing may claim **only after asking who is claiming** (`loop-becomes-a-flow`
#: design D3). `completed`, and nothing else today.
#:
#: Kept separate from `CLAIMABLE_LOOP_TASK_STATUSES` rather than added to it, which task 3.3 names
#: as the obvious wrong fix: that tuple answers a question about a status alone, and this one has
#: no answer without an actor. Widening it would say "any agent may claim finished work", which is
#: false for exactly one agent -- the one that finished it -- and that agent is the only one the
#: rule exists to stop.
REVIEWABLE_LOOP_TASK_STATUSES: tuple = tuple(sorted(REVIEWABLE_STATUSES))

#: The statuses meaning a reviewer already holds the task, claimable by nobody (finding F45).
#:
#: A firing that staffs a review moves the task here in the same commit that queues the turn --
#: `enter_selected_task` -- which is what takes it out of `REVIEWABLE_LOOP_TASK_STATUSES` and
#: stops the next tick offering the same finished work to the same reviewer again.
WITH_REVIEWER_LOOP_TASK_STATUSES: tuple = tuple(sorted(WITH_REVIEWER_STATUSES))


async def task_is_claimable_by(session: AsyncSession, task: Task, agent: str) -> bool:
    """Whether *agent* may be fired for *task* (`loop-becomes-a-flow` design D3).

    Claimability stopped being a property of a status here and became a question about a *(task,
    agent)* pair. Only one band needs the actor: a task in `completed` is claimable by anybody
    except the agent recorded as completing it, which is the whole review mechanism -- no handoff
    message, no review task row, nothing asked of the finishing agent that could be omitted.

    **`agent_that_completed` is called rather than reimplemented, and that is the correctness
    property rather than tidiness.** It is the same determination `_guard_author_is_not_reviewer`
    reads for `-> approved`/`rejected`/`revision_needed`, so a task this function offers an agent
    can never be one that agent is then refused for approving. Two implementations of "who finished
    this" would be free to drift into exactly that contradiction, and the loop would fire an agent
    at work it is structurally unable to sign off -- forever, since the refusal changes nothing
    about the queue.

    A `completed` task with **no recorded completion at all** is claimable by nobody, and this is
    the one place the two functions deliberately diverge. `_guard_author_is_not_reviewer` treats an
    unknown completer as *permitting*, which is right for a refusal: a guard that blocked every move
    it could not attribute would stop legitimate work over a missing history row. It is exactly
    wrong for an **offer**. Handing finished work to an agent the Hub cannot rule out as its author,
    when the guard will then also fail to rule it out, is self-approval reached by two permissive
    defaults agreeing -- the guard bypassed entirely, for precisely the tasks whose provenance is
    unknown.

    So the asymmetry is the safe direction of each: refuse to offer, permit to act.

    **Where the operator recorded the completion, the exclusion is what rules the author out, and
    the same argument therefore permits the offer** (F142). That case is not an absence: a person
    completed the task, and `agents_that_may_have_authored` names every agent any record associates
    with it -- the transitions, the assignee, and the runs bound to it. Read the new arm as the rule
    above being *applied*, not as an exception carved out of it: the reason a `None` completer was
    unclaimable is that nothing ruled the author out, and here something does. The residue is
    genuine: it is over-inclusive by construction, because with no completion row the author is not
    provable from anything and a source's silence is not evidence that an agent did not work the
    task. The cost of excluding an agent that did nothing is a review the flow reports it could not
    staff, which the operator sees; the cost of including one that wrote the work is a self-approval
    nobody sees.

    **Two sentences that used to stand here were false, and correcting them is part of F142's fix
    rather than tidy-up** (design D17) -- they are the reason the branch below looked safe to
    everyone who read it:

    - *"Every task that reaches `completed` through `apply_transition` records its completer, so
      this is the legacy and hand-written case only."* An operator completion reaches `completed`
      through `apply_transition` and records `actor_agent = NULL`, so the `None` population included
      **every task an operator finishes through the supported route** -- not a legacy remnant.
    - *"it stalls the queue and the operator reviews it, which is ... a state the operator can see
      and resolve."* Both halves were measured false on 2026-08-30. The stall reason was the queue's
      status histogram, which names no task; and `completed` reaches only `rejected` and
      `under_review`, so there is no exit that returns the work to an agent.

    What remains true is the narrow case the first sentence was reaching for: a task written
    straight into the status, or completed before the transition table existed, is still claimable
    by nobody -- and it is now *surfaced by name* rather than dropped in silence.

    **Found by a hang, not by reasoning.** The first version of this returned `completed_by !=
    agent`, which for `None` is `True`; `test_scheduler.py`'s spin test constructs its completed
    tasks directly, so the firing claimed one and spawned an agent the fixture had no reads queued
    for. Chasing that back is what surfaced the self-approval route above.
    """
    if task.status in CLAIMABLE_LOOP_TASK_STATUSES:
        return True
    if task.status not in REVIEWABLE_LOOP_TASK_STATUSES:
        return False
    from .task_transition_service import (
        agents_that_may_have_authored,
        agents_that_recorded_evidence_for,
        completion_attribution,
    )

    attribution = await completion_attribution(session, task.id)
    if attribution.agent is not None:
        # F505: an agent that recorded evidence for it is barred as well as its completer -- the
        # verdict guard refuses both, and an offer it would refuse is a review that cannot end.
        return attribution.agent != agent and agent not in await agents_that_recorded_evidence_for(
            session, task.id
        )
    if not attribution.recorded:
        return False
    # The operator completed it. **The same set the review arm excludes, called rather than
    # recomposed** -- two compositions of the same three terms are free to drift, and the two walks
    # disagreeing about one task is the failure this function's whole docstring is about.
    return agent not in await agents_that_may_have_authored(session, task)


async def candidate_is_startable(
    session: AsyncSession, task: Task, facts: "Optional[FiringFacts]" = None
) -> "tuple[bool, Optional[dependency_gate.DependencyRefusal]]":
    """Whether one claimable-status candidate may actually be started, and the refusal if not.

    **The single statement of a rule that had two implementations.** The firing
    (`_first_startable_candidate`) and the board (`_batch_loop_summaries`) must never disagree
    about which queue item is current -- that agreement is human-only check 13.1 of
    `task-dependencies`, and until `loop-becomes-a-flow` task 1.4 it was maintained by two copies
    of this rule kept carefully in step, with a comment on the board's copy saying it "mirrors"
    the firing's. Mirroring is what drift looks like before it happens; this module's own
    `_loop_queue_order` comment records the same shape.

    The board cannot simply call `_first_startable_candidate`: that walks one loop's queue, and
    `_batch_loop_summaries` computes every job's block in six fixed queries and never one query
    per job (`jobs.py` design D7). So what is shared is the per-candidate *rule*, not the query --
    each side keeps its own traversal and both ask this the same question.

    `in_progress` is startable without a fresh gate check: it is already running, no
    `-> in_progress` transition is about to happen, and a prerequisite that regressed underneath
    it is `task-dependencies` D8's "flagged, not stopped" case rather than a reason to skip past
    it. Every other claimable status is one `apply_transition` away from `in_progress` -- the same
    edge `dependency_gate.evaluate` guards -- so it is tested against that gate here.

    `blocked` joins `in_progress` in skipping the check, for the same reason stated differently:
    nothing is about to transition it either -- it is waiting on a person. Gating it would be
    asking whether work that is not about to start is allowed to start, and a refusal would hide
    it from the board, which is the one place the operator can see that the loop is waiting on
    them. It never reaches the *claim* regardless, because `CLAIMABLE_LOOP_TASK_STATUSES` excludes
    it; only `CURRENT_ITEM_TASK_STATUSES` lets it through, so the sets do that gating and this
    rule stays single.

    **`completed` joins them in `loop-becomes-a-flow` group 3, and this was caught by reviewing the
    spec against this function rather than by a failing test.** A `completed` task claimed for
    review is not one `apply_transition` away from `in_progress` -- it is one away from a review
    outcome, which `dependency_gate.evaluate` does not guard. Asking the gate about it would refuse
    finished work its *own* prerequisite had not cleared, and whether a prerequisite is approved
    has nothing whatever to do with whether the work may be looked at. The consequence of getting
    it wrong is quiet: the task is skipped from review, the queue stalls citing a gate, and the
    remedy the stall names is one nobody can act on.

    **`under_review` joins them for finding F45**, and the reason is the previous paragraph's,
    one step later: a task a reviewer already holds is not one `apply_transition` away from
    `in_progress` either -- it is one away from `approved` or `revision_needed`. The gate has no
    question to answer about it, and asking would produce the same unactionable stall.
    """
    if (
        task.status in ("in_progress", "blocked")
        or task.status in REVIEWABLE_LOOP_TASK_STATUSES
        or task.status in WITH_REVIEWER_LOOP_TASK_STATUSES
    ):
        return True, None
    if facts is not None:
        refusal = await facts.dependency_refusal(task)
    else:
        refusal = await dependency_gate.evaluate(session, task)
    return (not refusal.refuses), refusal


async def _loop_candidates(session: AsyncSession, loop: Loop) -> "list[Task]":
    """This loop's queue, in the order a firing considers it.

    One query, in one place, because there are now two walkers over it: `_first_startable_candidate`
    asks what *one named agent* may take, and `decide_firing` asks what *anyone* may take and who.
    Both must see the same rows in the same order or the board and the firing part company -- which
    is what `_loop_queue_order`'s own comment records happening the last time a derivation was
    duplicated here.

    The reviewable statuses are in the set as of `loop-becomes-a-flow` group 3. They are not
    claimable by status alone; whether any given one may be taken is answered per agent, further
    down.

    **The with-reviewer statuses joined them for finding F45, and not because a firing may claim
    one — it may not.** They are here so the walk can *see* them and record them as in-flight. A
    query that excluded them would leave `decide_firing` unable to distinguish a loop whose reviews
    are all running from a loop with nothing to do, and it would report the second: measured on the
    unfixed code, a queue holding one dispatched review returned `stalled` with the reason "no
    claimable task among 1 open (1 under_review)". That is finding F23 exactly, one band over.
    """
    return list(
        (
            await session.execute(
                select(Task)
                .where(
                    Task.loop_id == loop.id,
                    Task.status.in_(
                        CLAIMABLE_LOOP_TASK_STATUSES
                        + REVIEWABLE_LOOP_TASK_STATUSES
                        + WITH_REVIEWER_LOOP_TASK_STATUSES
                    ),
                )
                .order_by(*_loop_queue_order())
            )
        )
        .scalars()
        .all()
    )


async def _first_startable_candidate(
    session: AsyncSession, loop: Loop, *, agent: str
) -> "tuple[Optional[Task], list[tuple[Task, dependency_gate.DependencyRefusal]]]":
    """Walks the loop's claimable-status queue in order (design D10, `task-dependencies` section 9)
    and returns the first task the dependency gate would not refuse, plus every gated candidate
    skipped along the way -- so a firing that claims nothing can say why rather than only that it
    did not.

    `in_progress` needs no fresh gate check and is always returned immediately: it is already
    running, no `-> in_progress` transition is about to happen, and a prerequisite that regressed
    under it is D8's "flagged, not stopped" case, not a reason to skip past it. Every other
    claimable status (`pending`, `assigned`, `revision_needed`) is one `apply_transition` away from
    `in_progress` -- the same edge `dependency_gate.evaluate` guards -- so checking it here is what
    makes claimability and startability agree
    (design D10) instead of the loop re-claiming a task the gate will only refuse.

    Uses `dependency_gate.evaluate` directly rather than a second readiness computation -- two
    implementations of "are this task's dependencies met" is the exact drift shape
    `_loop_queue_order`'s own comment already records.

    **Takes the acting agent as of `loop-becomes-a-flow` group 3.** The candidate set widened to
    include the reviewable statuses, whose claimability has no answer without knowing who is
    asking, so this walk now filters each candidate through `task_is_claimable_by` before testing
    whether it is startable. A queue whose only finished task was finished by *this* agent
    therefore walks past it and reports nothing claimable, exactly as it did before the widening --
    which is what keeps a single-agent loop's behaviour unchanged by this group.
    """
    candidates = await _loop_candidates(session, loop)
    gated: "list[tuple[Task, dependency_gate.DependencyRefusal]]" = []
    for task in candidates:
        if not await task_is_claimable_by(session, task, agent):
            # Not gated -- gating is a statement about prerequisites, and this is a statement about
            # who is asking. Putting it in `gated` would make the stall reason say the queue was
            # waiting on an approval when it is waiting on a second agent.
            continue
        startable, refusal = await candidate_is_startable(session, task)
        if not startable:
            assert refusal is not None  # only the gated branch reports not-startable
            gated.append((task, refusal))
            continue
        return task, gated
    return None, gated


async def _sent_back_thread(
    session: AsyncSession, selection: "LoopSelection"
) -> Optional[Conversation]:
    """The conversation a sent-back task's builder last worked it in, reopened if the Hub archived
    it (`sent_back_task_conversation`), or None for a fresh one: a review, or work not sent back."""
    task = selection.task
    if task is None or selection.is_review or task.status != "revision_needed":
        return None
    return await sent_back_task_conversation(
        session, project_id=task.project_id, agent=selection.agent, task_id=task.id
    )


async def enter_selected_task(
    session: AsyncSession,
    task: Task,
    *,
    agent: str,
    is_review: bool,
    origin: str = ORIGIN_ACTOR,
    job_id: Optional[str] = None,
    actor: Optional[TransitionActor] = None,
) -> None:
    """Move *task* into the status its selection implies, and record who holds it.

    *actor* is who the move is recorded as: the operator unless a caller names the run the Hub is
    acting as (`origin` `runtime`, the dispatch's own review of finished work -- HSTRR-6).

    **What dispatching a review does to a task, stated once.** Three callers: this module's
    `_do_fire_job` and `_stage_selection`, which stage a flow's own selection of ordinary work, and
    `agent_trigger.trigger_agent_directly`, which stages every review -- the operator's (finding
    F76) and, since `a-flow-stages-its-review-in-the-dispatch` (D1), the flow's own, at the dispatch
    and under its rollback, so a refused dispatch leaves the task as it was (F327). Public, and named without a leading underscore, because that third caller lives
    in another module: a review dispatched by hand used to provision the reviewer's checkout and
    staff nothing, so the reviewer could not move the task, and the repair was to give this
    statement a third caller rather than a second copy.

    The two halves are symmetric and only one of them existed until finding F45:

    * ordinary work enters at `pending -> assigned`, and a task already `assigned` or
      `in_progress` is being *resumed*, so its status is left alone (design D3);
    * a review enters at `completed -> under_review`, which is the same statement one band over --
      the task is no longer awaiting a handoff, somebody has it.

    **The review half is what closes F45.** Without it a dispatched review left the task in
    `completed`, which is precisely `REVIEWABLE_STATUSES`, so the ladder resolved the same reviewer
    for the same finished work on every subsequent tick. `stop_when_queue_empties` could not end it
    -- `completed` is not terminal -- so with no token budget the only bound was the operator
    noticing, and nothing on the board said anything was wrong.

    It also makes the reviewer's own instructions true. The turn context tells a reviewer to report
    through `revision_needed`, and `TRANSITIONS` does not offer an agent that edge from `completed`
    (F832 gave the operator one) -- an agent's `completed` reaches only `under_review`. A reviewer that followed the instruction literally was
    refused, and one that found the work correct had no legal exit at all; measured across this
    Hub's history, no flow-dispatched reviewer had ever recorded a transition. Entering the review
    at `under_review` puts both `approved` and `revision_needed` one legal edge away.

    Extracted rather than written twice. Both `_do_fire_job` and `_stage_selection` stage a
    selection, ~330 lines apart, and each carried its own copy of the `pending -> assigned` move;
    adding the review half to one and not the other is exactly the drift this module's own
    `_loop_queue_order` comment warns about.
    """
    # The selection's agent, not the job's: from group 2 these differ whenever a flow staffs a task
    # with someone other than the job's own agent, and a task assigned to the job's agent while
    # another works it is the first place that divergence would become a lie the board repeats.
    #
    # **Written before the transition, not after** (finding F70). `_guard_reviewer_is_not_the_author`
    # refuses `-> under_review` while the task still names the agent that completed it, which is
    # exactly what `assignee` holds at this moment on a flow-staffed review. Assigning afterwards
    # left the guard reading the author and refusing the flow's own correct staffing. Both writes
    # are staged and the caller commits them together, so this is an ordering change within one
    # transaction and nothing observes the intermediate state.
    task.assignee = agent
    if is_review:
        if task.status in WITH_REVIEWER_LOOP_TASK_STATUSES:
            # Already with a reviewer. Reachable when a firing re-stages a selection whose entry
            # was queued but whose turn never started; moving again would be an illegal edge.
            #
            # Also how an F70-wedged row recovers: the walk routes a task whose reviewer is its own
            # author back through the ladder, the dispatch's holder check lets the reviewer it chose
            # replace that author (`agent_trigger.holder_may_be_replaced`), and it arrives here
            # already in `under_review`. The assignment above is the whole repair -- a real
            # reviewer replaces the author, and no edge is travelled.
            pass
        elif task.status in REVIEWABLE_LOOP_TASK_STATUSES:
            await apply_transition(
                session, task, "under_review", actor or operator(), origin=origin, job_id=job_id
            )
    elif task.status == "pending":
        await apply_transition(session, task, "assigned", operator(), origin=origin, job_id=job_id)


async def _claim_loop_task(session: AsyncSession, loop: Loop, *, agent: str) -> "list[Task]":
    """The queue items this firing works on (design D3): resume the loop's existing active task
    (`in_progress` or `assigned`) if one exists, else claim the oldest startable
    `pending` one -- skipping past a gated candidate in queue order rather than claiming it and
    letting the dependency gate refuse the transition (design D10, section 9).

    Shares both its candidate set (`CLAIMABLE_LOOP_TASK_STATUSES`) and its ordering
    (`_loop_queue_order`) with `_batch_loop_summaries`'s "current item" derivation, so the board
    and the firing answer the same question the same way -- they are the two halves of human-only
    check 13.1, and it only means anything if they cannot drift.

    **Set-valued, and still exactly one member** (`loop-becomes-a-flow` group 1). A flow may staff
    several tasks at once; a loop staffs one. Group 1 changes only the shape of the answer so that
    the widening in group 5 is a change to *how many* are selected rather than to every caller's
    signature at the same time. Until then this returns zero or one, and `[]` is the empty case --
    never `None`, so `if not claimed` keeps working while `len()` and iteration become safe.

    **A list, not a Python `set`.** `tasks.md` 1.3 says "set" in the sense of set-valued rather
    than scalar; read as the type it would be wrong. Iteration over a `set` of ORM rows follows
    identity hashes, so once this holds more than one member a flow would pair tasks with agents
    in an order that varies between runs -- and the proposal requires a firing to select "a task
    and an agent, both deterministically". `_loop_queue_order` is where that determinism comes
    from, so the collection has to preserve it.
    """
    task, _gated = await _first_startable_candidate(session, loop, agent=agent)
    return [] if task is None else [task]


@dataclass(frozen=True)
class LoopSelection:
    """One thing a firing decided to do: a task, and the agent to do it.

    **`loop-becomes-a-flow` group 2, design D2.** Until this existed a firing selected a task and
    read the agent off `AIJob.agent`, so "who works this queue" was a property of the job rather
    than of the selection. A flow needs it to be a property of the selection — a reviewer is a
    different agent for the same queue — while `AIJob.agent` stays `NOT NULL` and keeps meaning
    *the agent this job fires when nothing says otherwise*.

    Frozen because a selection is a decision already taken. Anything that wants a different agent
    makes a different selection, which is also what makes design D6 ("one agent, one task, per
    firing") checkable: it is a property of a list of these, not of mutable state.
    """

    task: Task
    agent: str
    #: Whether this selection is a *review* of finished work rather than ordinary work on it
    #: (`loop-becomes-a-flow` design D9). Carried on the selection rather than re-derived from the
    #: task's status at the point of use, because by then the status may have moved and because the
    #: one consumer that matters -- `new_entry`'s `review_task_id` -- is three call layers away.
    is_review: bool = False


async def _stall_run_to_increment(
    session: AsyncSession,
    job_id: str,
    stall_reason: str,
    exclude_run_id: Optional[str],
    status: str = "skipped",
) -> "Optional[JobRun]":
    """The `JobRun` this stall should count against, or `None` to write a new row.

    **`loop-notices-and-reacts` design D6.** A loop ticking against a stalled queue writes one row
    per tick saying the same thing, and `JobRun` is what the last-ten-runs view and the "is this
    loop running" check both read -- so at a five-minute cadence a stall buries the firings that
    did work under twelve identical rows an hour and a healthy loop reads as dead.

    "The same stall" is deliberately narrow: the **most recent** run for this job is itself a stall
    record *and* its reason is unchanged. Narrow in both directions on purpose --

    * Most recent, so a stall that resumed and stalled again gets its own row rather than
      resurrecting a count from before the work happened.
    * Same reason, so a stall that changes shape stays visible instead of hiding inside a growing
      number. The reason names how many tasks are open and in which statuses, so it moves whenever
      the queue does.

    `exclude_run_id` is the run this firing has already constructed. Without it the newest row is
    always this firing's own and nothing ever matches. `None` where the firing has no row of its
    own in the session (F413's crash before its row, or after discarding it).

    `status` is `failed` for a crash that recurs every tick (F413), counted the same way and for
    the same reason.
    """
    from sqlalchemy import select

    query = select(JobRun).where(JobRun.job_id == job_id)
    if exclude_run_id is not None:
        query = query.where(JobRun.id != exclude_run_id)
    latest = (
        (await session.execute(query.order_by(JobRun.fired_at.desc()).limit(1))).scalars().first()
    )
    if latest is None:
        return None
    if latest.status != status or latest.error_summary != fit_error_summary(stall_reason):
        return None
    return latest


async def _held_job_coalesce_reason(
    session: AsyncSession, job: AIJob, exclude_run_id: str
) -> Optional[str]:
    """Why a plain job's firing should add nothing, or `None` to queue as usual (design D7).

    Both halves are needed. The agent is held, **and** an entry is still queued for it on a
    conversation one of this job's earlier firings names -- the correlation
    `finalize_job_run_for_conversation` uses. A hold that came from a refusal elsewhere, with none
    of this job's input waiting, lets the first firing queue: one copy is the instruction kept.
    """
    from .db.models import InboundQueueEntry

    hold = await provider_hold(session, job.project_id, job.agent)
    if hold is None:
        return None
    earlier = select(JobRun.conversation_id).where(
        JobRun.job_id == job.id,
        JobRun.id != exclude_run_id,
        JobRun.conversation_id.isnot(None),
    )
    waiting = (
        await session.execute(
            select(InboundQueueEntry.id)
            .where(
                InboundQueueEntry.project_id == job.project_id,
                InboundQueueEntry.agent == job.agent,
                InboundQueueEntry.state == "queued",
                InboundQueueEntry.conversation_id.in_(earlier),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if waiting is None:
        return None
    return hold_coalesce_reason(job.agent, hold)


async def _discard_unused_run(session: AsyncSession, run: JobRun) -> None:
    """Drop a `JobRun` this firing built but must not persist (design D6).

    `session.add` has already been called by the time a firing knows it will not record a row.
    Which disposal applies depends on whether an intervening query autoflushed it -- `delete`
    refuses an object that was never flushed, and `expunge` alone would leave a flushed row in the
    database. Both are handled rather than assumed, because the autoflush depends on what else the
    firing happened to query first.
    """
    if run in session.new:
        session.expunge(run)
    else:
        await session.delete(run)


#: What a firing decided to do. The fourth is the flow's, and arrived with it (finding F23).
DECISION_CLAIM = "claim"
DECISION_STALLED = "stalled"
DECISION_PROCEED_EMPTY = "proceed_empty"
#: Every candidate is already being worked by an agent mid-turn. Distinct from `DECISION_STALLED`,
#: which means the queue is *waiting* on something, and from `DECISION_PROCEED_EMPTY`, which fires
#: an agent to fill a queue that has nothing in it. Here the queue is full and moving, and the right
#: thing for this firing to do is nothing at all -- see `FiringDecision._cannot_staff`.
DECISION_IN_FLIGHT = "in_flight"


@dataclass(frozen=True)
class ReviewerChoice:
    """The outcome of `resolve_reviewer` — one rung of design D4's ladder, and which one.

    Carries the rung rather than only the answer, because rung 1b and rung 3 are both "no agent"
    and mean opposite things to an operator. 1b is *a name was given and it is wrong*, which the
    operator fixes by correcting the document. 3 is *nobody was named and nobody is free*, which
    they fix by adding an agent or waiting. A single `Optional[str]` would collapse them, and the
    surfacing that D4 asks for would have nothing to say.
    """

    #: The agent to fire, or `None` when no rung produced one.
    agent: Optional[str] = None
    #: Which rung answered: "declared", "unresolved", "available", "deferred", or "unstaffed".
    #: "deferred" is not a rung of D4's ladder — it is design D6 interrupting one, and it is kept
    #: distinct from "unstaffed" because the two ask opposite things of the operator. Unstaffed
    #: needs them (add an agent, free one, fix a name); deferred needs nothing at all, since the
    #: agent is merely taken by this same firing and the next tick will find them again.
    rung: str = "unstaffed"
    #: Operator-facing explanation. Set on every rung that produced no agent.
    reason: Optional[str] = None


@dataclass(frozen=True)
class Holding:
    """One live task an agent is the assignee of, and whether anything will move it.

    `reachable` is the fact D1 exists to compute: `loop_id in live or (task_id, assignee) in
    queued`, the same test `_agents_that_are_free` has always applied. An unreachable holding
    (finding this task's `loop_id` names no loop, or names one that has ended, and nothing is
    queued for it) stays on the record rather than being filtered out here -- rung 3's naming
    (design D2, not built by this group) needs to tell the two apart, and filtering here would
    throw away the fact it needs.
    """

    task_id: str
    status: str
    loop_id: Optional[str]
    reachable: bool
    #: What a sentence calls the task: its readable id, or the stored id on a row without one.
    display_id: Optional[str] = None


@dataclass(frozen=True)
class AgentAvailability:
    """One non-archived agent's staffing-relevant state, read once so rung 2's pool and rung 3's
    naming (design D2) can both be derived from it instead of reading the database twice.

    `held` is kept separate from `running` (`a-spent-allowance-holds-the-queue`, D6, R6-1): both
    make `schedule_agent` refuse a start, but clause 4 of the unstaffed sentence must be able to
    tell a hold from a running turn, so folding one into the other here would erase the fact it
    needs.
    """

    name: str
    has_runner: bool
    running: bool
    held: bool
    holdings: "tuple[Holding, ...]" = ()


class FiringFacts:
    """The project-wide facts a firing decision reads, each read at most once per holder.

    `the-app-stays-responsive-while-agents-run`, design D6: `GET /loops` and `GET /jobs` decide
    every loop's firing to label it, and each decision used to re-read the roster, the provider
    holds, the running turns, the queued attendance, its documents and its agents' configs --
    several times over, since the pool, the withheld judges and the walk each asked for themselves:
    266 statements for four loops. A board request holds one of these for all its loops; a decision
    given none makes its own, so its own several askers still share one read.

    Each fact is the same query, or the same rows filtered the same way, as the reader it replaces,
    so a decision answers the same with or without a shared holder. Per-loop reads (a loop's
    candidates and its status counts) are read for every loop of the project in one statement.

    **Rows are also kept, not only answers.** SQLAlchemy's identity map holds rows weakly, so a
    `session.get` for the project, a document or a runner re-reads it once nobody refers to it any
    more -- which is why `project_limits`, `resolve_project_workspace` and every document read each
    cost a statement. Holding them here lets those `get`s answer from the map.

    **Only for reads that nothing writes between.** `decide_firing` writes nothing, so one holder
    may span the decisions of a whole board request. A firing that acts on its decision -- claims,
    queues, schedules -- must not carry a holder past that write into the next decision.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._memo: "Dict[tuple, Any]" = {}

    async def _once(self, key: tuple, compute: Any) -> Any:
        if key not in self._memo:
            self._memo[key] = await compute()
        return self._memo[key]

    async def roster(self, project_id: str) -> "list[AgentAvailability]":
        """`_roster_availability`'s answer, read once."""
        return await self._once(
            ("roster", project_id),
            lambda: _read_roster_availability(self._session, project_id, self),
        )

    async def project(self, project_id: str) -> Any:
        from .db.models import Project

        return await self._once(
            ("project", project_id), lambda: self._session.get(Project, project_id)
        )

    async def profiles_run_in_parallel(self, project_id: str) -> bool:
        """The project's "profiles run in parallel" switch (`turn_scheduler.profiles_run_in_parallel`),
        from the project row this holder already read."""
        project = await self.project(project_id)
        return bool(project is not None and project.profiles_run_in_parallel)

    async def loops(self, project_id: str) -> "list[Loop]":
        async def read() -> "list[Loop]":
            from .db.models import Build

            await self.project(project_id)
            # Each loop with the build it serves, if any (`builds.py`), in the same statement: a
            # build's flow staffs only its people, and the board must not pay a read for it.
            rows = (
                await self._session.execute(
                    select(Loop, Build)
                    .outerjoin(Build, Build.loop_id == Loop.id)
                    .where(Loop.project_id == project_id)
                )
            ).all()
            loops: "list[Loop]" = []
            seen: "Set[str]" = set()
            builds: "list[Any]" = []
            for loop, build in rows:
                if loop.id not in seen:
                    seen.add(loop.id)
                    loops.append(loop)
                if build is not None:
                    builds.append(build)
            # Looked up once per loop and per task by a board read (HSB-8): by key, not by scan.
            # The first build of each loop and id, as the scan they replace found it.
            by_loop: "Dict[Optional[str], Any]" = {}
            by_id: "Dict[str, Any]" = {}
            for build in builds:
                by_loop.setdefault(build.loop_id, build)
                by_id.setdefault(build.id, build)
            self._memo[("builds_by_loop", project_id)] = by_loop
            self._memo[("builds_by_id", project_id)] = by_id
            return loops

        return await self._once(("loops", project_id), read)

    async def build_of_loop(self, loop: Loop) -> Any:
        """The build *loop* serves, or None (a loop no build owns runs as before)."""
        await self.loops(loop.project_id)
        return self._memo[("builds_by_loop", loop.project_id)].get(loop.id)

    async def build_by_id(self, project_id: str, build_id: Optional[str]) -> Any:
        if not build_id:
            return None
        await self.loops(project_id)
        found = self._memo[("builds_by_id", project_id)].get(build_id)
        if found is None:
            from .db.models import Build

            found = await self._session.get(Build, build_id)
        return found

    async def live_loop_ids(self, project_id: str) -> "Set[str]":
        """Loops that have not ended: `ending_state IS NULL` and `archived_at IS NULL` (design D2
        of `a-task-nothing-will-move-holds-nobody`)."""
        return {
            loop.id
            for loop in await self.loops(project_id)
            if loop.ending_state is None and loop.archived_at is None
        }

    async def open_tasks(self, loop: Loop) -> "list[Task]":
        """*loop*'s tasks in `CURRENT_ITEM_TASK_STATUSES`, in `_loop_queue_order` -- the board's
        current-item candidates. One statement for every loop of the project."""
        return list((await self._open_tasks_by_loop(loop.project_id)).get(loop.id, ()))

    async def _open_tasks_by_loop(self, project_id: str) -> "Dict[str, list[Task]]":
        async def read() -> "Dict[str, list[Task]]":
            ids = [row.id for row in await self.loops(project_id)]
            by_loop: "Dict[str, list[Task]]" = {}
            rows = (
                await self._session.execute(
                    select(Task)
                    .where(Task.loop_id.in_(ids), Task.status.in_(CURRENT_ITEM_TASK_STATUSES))
                    .order_by(Task.loop_id, *_loop_queue_order())
                )
            ).scalars()
            for task in rows:
                by_loop.setdefault(task.loop_id, []).append(task)
            return by_loop

        return await self._once(("open_tasks", project_id), read)

    async def loop_candidates(self, loop: Loop) -> "list[Task]":
        """`_loop_candidates`'s answer: the same order, less the board-only `blocked` status."""
        statuses = set(
            CLAIMABLE_LOOP_TASK_STATUSES
            + REVIEWABLE_LOOP_TASK_STATUSES
            + WITH_REVIEWER_LOOP_TASK_STATUSES
        )
        return [task for task in await self.open_tasks(loop) if task.status in statuses]

    async def status_counts(self, loop: Loop) -> "Dict[str, int]":
        """*loop*'s task count per status, every status. One statement for every loop."""

        async def read() -> "Dict[str, Dict[str, int]]":
            ids = [row.id for row in await self.loops(loop.project_id)]
            counts: "Dict[str, Dict[str, int]]" = {}
            rows = await self._session.execute(
                select(Task.loop_id, Task.status, func.count())
                .where(Task.loop_id.in_(ids))
                .group_by(Task.loop_id, Task.status)
            )
            for loop_id, task_status, count in rows.all():
                counts.setdefault(loop_id, {})[task_status] = count
            return counts

        return dict((await self._once(("counts", loop.project_id), read)).get(loop.id, {}))

    async def approved_tasks_landing(self, loop: Loop, states: "Sequence[str]") -> int:
        """`_approved_tasks_landing`'s answer. One statement for every loop, and none where *loop*
        holds no approved task (read from `status_counts`, which the walk has already paid for)."""
        if not (await self.status_counts(loop)).get("approved"):
            return 0

        async def read() -> "Dict[str, Dict[str, int]]":
            ids = [row.id for row in await self.loops(loop.project_id)]
            counts: "Dict[str, Dict[str, int]]" = {}
            found = await landing_queue.unlanded(self._session, Task.loop_id.in_(ids))
            if not found:
                return counts
            loop_of = dict(
                (
                    await self._session.execute(
                        select(Task.id, Task.loop_id).where(Task.id.in_(list(found)))
                    )
                ).all()
            )
            for task_id, (landing_state, _) in found.items():
                per_loop = counts.setdefault(loop_of[task_id], {})
                per_loop[landing_state] = per_loop.get(landing_state, 0) + 1
            return counts

        by_state = (await self._once(("landing", loop.project_id), read)).get(loop.id, {})
        return sum(count for landing_state, count in by_state.items() if landing_state in states)

    async def _running_runs(self, project_id: str) -> "list[tuple]":
        async def read() -> "list[tuple]":
            return list(
                (
                    await self._session.execute(
                        select(Run.agent, Run.task_id).where(
                            Run.project_id == project_id, Run.status == "running"
                        )
                    )
                ).all()
            )

        return await self._once(("runs", project_id), read)

    async def running_agents(self, project_id: str) -> "Set[str]":
        """`_agents_running_a_turn`'s answer."""
        return {agent for agent, _ in await self._running_runs(project_id)}

    async def running_tasks(self, project_id: str) -> "Dict[str, str]":
        """`tasks_held_by_a_running_turn`'s answer."""
        return {
            task_id: agent
            for agent, task_id in await self._running_runs(project_id)
            if task_id and agent
        }

    async def running_task_ids(self, project_id: str) -> "frozenset":
        """`task_attribution.live_runs`'s task ids, for this project."""
        return frozenset(task_id for _, task_id in await self._running_runs(project_id) if task_id)

    async def agent_running_on(self, project_id: str, task_id: str) -> Optional[str]:
        """The agent of a running turn bound to *task_id*, if any."""
        return next(
            (agent for agent, bound in await self._running_runs(project_id) if bound == task_id),
            None,
        )

    async def dependency_refusal(self, task: Task) -> "dependency_gate.DependencyRefusal":
        """`dependency_gate.evaluate`'s answer for *task*, read in one statement for every
        candidate of the project's loops that reaches the gate."""
        key = ("gate", task.id)
        if key not in self._memo:
            gated = [
                row
                for rows in (await self._open_tasks_by_loop(task.project_id)).values()
                for row in rows
                if row.status in CLAIMABLE_LOOP_TASK_STATUSES and row.status != "in_progress"
            ]
            batch = await dependency_gate.evaluate_many(self._session, [*gated, task])
            for task_id, refusal in batch.items():
                self._memo.setdefault(("gate", task_id), refusal)
        return self._memo[key]

    async def _review_task_ids(self, task: Task) -> "list[str]":
        """Every task of the project's loops a walk may ask authorship of -- the reviewable and
        with-reviewer candidates -- so those reads are taken once for all of them. *task* is
        included in case it is not among them."""
        statuses = set(REVIEWABLE_LOOP_TASK_STATUSES + WITH_REVIEWER_LOOP_TASK_STATUSES)
        by_loop = await self._open_tasks_by_loop(task.project_id)
        ids = {row.id for rows in by_loop.values() for row in rows if row.status in statuses}
        return sorted(ids | {task.id})

    async def completion(self, task: Task) -> Any:
        """`completion_attribution`'s answer for *task*."""
        from .task_transition_service import completion_attributions

        key = ("completion", task.id)
        if key not in self._memo:
            ids = await self._review_task_ids(task)
            for task_id, answer in (await completion_attributions(self._session, ids)).items():
                self._memo.setdefault(("completion", task_id), answer)
        return self._memo[key]

    async def evidence_authors(self, task: Task) -> "Set[str]":
        """`agents_that_recorded_evidence_for`'s answer for *task*."""
        from .task_transition_service import evidence_authors_by_task

        key = ("evidence_authors", task.id)
        if key not in self._memo:
            ids = await self._review_task_ids(task)
            for task_id, answer in (await evidence_authors_by_task(self._session, ids)).items():
                self._memo.setdefault(("evidence_authors", task_id), answer)
        return self._memo[key]

    async def cli_holds(self, project_id: str) -> "Dict[str, Any]":
        """`agent_cli_holds`' answer: each held agent's readings by CLI, read at one `now`."""
        return await self._once(
            ("cli_holds", project_id), lambda: agent_cli_holds(self._session, project_id)
        )

    async def holds(self, project_id: str) -> "Dict[str, Any]":
        """`agent_holds`' answer -- each agent held on its default entry's CLI -- from the readings
        and the agents this holder already read, so it costs no statement of its own."""

        async def read() -> "Dict[str, Any]":
            by_agent = await self.cli_holds(project_id)
            if not by_agent:
                return {}
            agents = await self.agents(project_id)
            runners = self._memo.get(("runners", project_id), {})
            defaults = {
                agent.name: runners[agent.runner_id].cli
                for agent in agents
                if agent.runner_id in runners
            }
            held: Dict[str, Any] = {}
            for agent, readings in by_agent.items():
                hold = hold_on(readings, defaults.get(agent))
                if hold is not None:
                    held[agent] = hold
            return held

        return await self._once(("holds", project_id), read)

    async def held_agents(self, project_id: str) -> "Set[str]":
        """`agents_held`'s answer: held on the default entry's CLI."""
        return set(await self.holds(project_id))

    async def _pool_clis(self, project_id: str) -> "Dict[str, Set[str]]":
        """The CLIs each agent's pool holds entries on, read with the agents (`agents`)."""
        await self.agents(project_id)
        return self._memo[("pool_clis", project_id)]

    async def held_for(self, project_id: str, agent: str, task: Task) -> bool:
        """Whether a provider hold stops *agent*'s work on *task* (FR-11 of `a-profile-runs-each-
        task-on-a-runner-and-model-chosen-from-its-pool`): a hold is on one CLI, so the question is
        which CLI the task's builder run would launch on, by start precedence. Nothing more is read
        for an agent held nowhere, and the entry is resolved only for a pool on several CLIs."""
        readings = (await self.cli_holds(project_id)).get(agent)
        if not readings:
            return False
        key = ("held_for", agent, task.id)
        if key not in self._memo:
            clis = (await self._pool_clis(project_id)).get(agent, set())
            cli: Optional[str]
            if len(clis) == 1:
                (cli,) = clis
            elif not clis:
                held = (await self.holds(project_id)).get(agent)
                self._memo[key] = held is not None
                return bool(self._memo[key])
            else:
                from . import launch_entry
                from .db.models import Runner

                row = next((a for a in await self.agents(project_id) if a.name == agent), None)
                cli = None
                if row is not None:
                    entry = await launch_entry.resolve(
                        self._session, row, task=task, fix=False, role=launch_entry.BUILDER
                    )
                    runner = await self._session.get(Runner, entry.runner_id) if entry else None
                    cli = runner.cli if runner is not None else None
            self._memo[key] = hold_on(readings, cli) is not None
        return bool(self._memo[key])

    async def attendance(self, project_id: str) -> Any:
        async def read() -> Any:
            await self.project(project_id)
            running = await self.running_tasks(project_id)
            return await task_attendance(self._session, project_id, running=running)

        return await self._once(("attendance", project_id), read)

    async def agents(self, project_id: str) -> "list[Agent]":
        """Every agent of the project, archived ones too, in name order, with their runners."""

        async def read() -> "list[Agent]":
            from sqlalchemy.orm import aliased

            from .db.models import AgentPoolEntry, Runner

            # With the CLI of each pool entry's runner (`held_for`), in the same statement: one
            # row per entry, so an agent repeats once per entry and is kept once.
            pool_runner = aliased(Runner)
            rows = (
                await self._session.execute(
                    select(Agent, Runner, pool_runner.cli)
                    .outerjoin(Runner, Runner.id == Agent.runner_id)
                    .outerjoin(AgentPoolEntry, AgentPoolEntry.agent_id == Agent.id)
                    .outerjoin(pool_runner, pool_runner.id == AgentPoolEntry.runner_id)
                    .where(Agent.project_id == project_id)
                    .order_by(Agent.name)
                )
            ).all()
            self._memo[("runners", project_id)] = {
                runner.id: runner for _, runner, _ in rows if runner is not None
            }
            pool_clis: Dict[str, Set[str]] = {}
            agents: "list[Agent]" = []
            for agent, _, cli in rows:
                if agent.name not in pool_clis:
                    pool_clis[agent.name] = set()
                    agents.append(agent)
                if cli is not None:
                    pool_clis[agent.name].add(cli)
            self._memo[("pool_clis", project_id)] = pool_clis
            return agents

        return await self._once(("agents", project_id), read)

    async def archived_agents(self, project_id: str) -> "Set[str]":
        return {row.name for row in await self.agents(project_id) if row.lifecycle == "archived"}

    async def named_reviewers(self, project_id: str, document_id: str) -> "Set[str]":
        from . import review_turn

        await self.documents(project_id)
        return await self._once(
            ("judges", project_id, document_id),
            lambda: review_turn.named_reviewers(self._session, project_id, document_id),
        )

    async def documents(self, project_id: str) -> "list[Any]":
        """The documents the project's loops declare, kept so `_document_payload`'s `get`, and
        its workspace's project `get`, are answered from the identity map."""

        async def read() -> "list[Any]":
            from .db.models import SpecDocument

            await self.project(project_id)
            ids = sorted(
                {
                    loop.spec_document_id
                    for loop in await self.loops(project_id)
                    if loop.spec_document_id
                }
            )
            if not ids:
                return []
            return list(
                (await self._session.execute(select(SpecDocument).where(SpecDocument.id.in_(ids))))
                .scalars()
                .all()
            )

        return await self._once(("documents", project_id), read)

    async def is_read_only(self, project_id: str, agent: str) -> bool:
        """`is_read_only_agent`'s answer, merged from rows read once for the whole project."""
        from .launchability import agent_config_from_rows, is_read_only_config

        async def read() -> bool:
            agent_row = next(
                (row for row in await self.agents(project_id) if row.name == agent), None
            )
            runner_row = None
            if agent_row is not None and agent_row.runner_id:
                runner_row = self._memo[("runners", project_id)].get(agent_row.runner_id)
            session_data = await self._session_data(project_id)
            return is_read_only_config(
                agent_config_from_rows(session_data, agent, agent_row, runner_row)
            )

        return await self._once(("read_only", project_id, agent), read)

    async def _session_data(self, project_id: str) -> "Dict[str, Any]":
        async def read() -> "Dict[str, Any]":
            from .db.models import ProjectSession

            row = (
                (
                    await self._session.execute(
                        select(ProjectSession).where(ProjectSession.project_id == project_id)
                    )
                )
                .scalars()
                .first()
            )
            return row.data if row else {}

        return await self._once(("session_data", project_id), read)


async def _roster_availability(
    session: AsyncSession, project_id: str, facts: "Optional[FiringFacts]" = None
) -> "list[AgentAvailability]":
    """The roster read below, through *facts* when the caller holds one (design D6)."""
    return await (facts or FiringFacts(session)).roster(project_id)


async def _read_roster_availability(
    session: AsyncSession, project_id: str, facts: FiringFacts
) -> "list[AgentAvailability]":
    """One record per non-archived agent, in name order -- the single read `_agents_that_are_free`
    and `resolve_reviewer` both derive their answers from (design D1, re-derived against (f) at
    R5-R7).

    Reads exactly the queries `_agents_that_are_free` always has: running turns, live (not ended,
    not archived) loops, queued turns within the hop budget, and every live-status task with an
    assignee. See that function's docstring for why each one is the fact it is.
    """
    from .task_transitions import LIVE_STATUSES

    running_agents = await facts.running_agents(project_id)
    held_agents = await facts.held_agents(project_id)
    live = await facts.live_loop_ids(project_id)
    attendance = await facts.attendance(project_id)
    holdings = (
        await session.execute(
            select(Task.id, Task.assignee, Task.loop_id, Task.status, Task.readable_id).where(
                Task.project_id == project_id,
                Task.assignee.isnot(None),
                Task.status.in_(tuple(sorted(LIVE_STATUSES))),
            )
        )
    ).all()
    holdings_by_agent: "Dict[str, list[Holding]]" = {}
    for task_id, assignee, loop_id, status, readable_id in holdings:
        holdings_by_agent.setdefault(assignee, []).append(
            Holding(
                task_id=task_id,
                status=status,
                loop_id=loop_id,
                reachable=loop_id in live or attendance.has_turn(task_id, assignee),
                display_id=readable_id,
            )
        )
    # **A review turn waiting for an agent books it on that task** (D4 of
    # `a-flow-stages-its-review-in-the-dispatch`). The reviewer used to hold the `under_review`
    # task from the firing on; now it holds nothing until the dispatch stages it, and without this
    # the next firing could give it a second review while the first waits. Only where the task is
    # still reviewable or in review: a decided task's entry stays queued until it is given up, and
    # must not book its reviewer on an `approved` task meanwhile.
    review_pairs = sorted(
        (task_id, agent) for (task_id, agent), how in attendance.pairs.items() if how.review
    )
    if review_pairs:
        reviewed = (
            await session.execute(
                select(Task.id, Task.assignee, Task.loop_id, Task.status, Task.readable_id).where(
                    Task.project_id == project_id,
                    Task.id.in_(sorted({task_id for task_id, _ in review_pairs})),
                    Task.status.in_(
                        tuple(REVIEWABLE_LOOP_TASK_STATUSES)
                        + tuple(WITH_REVIEWER_LOOP_TASK_STATUSES)
                    ),
                )
            )
        ).all()
        by_id = {row[0]: row for row in reviewed}
        for task_id, agent in review_pairs:
            row = by_id.get(task_id)
            if row is None or row[1] == agent:
                continue
            holdings_by_agent.setdefault(agent, []).append(
                Holding(
                    task_id=task_id,
                    status=row[3],
                    loop_id=row[2],
                    reachable=True,
                    display_id=row[4],
                )
            )
    # **The Hub's own mender is not on the roster** (loop-df5f74816122, 2026-10-25): it is the
    # repair agent a stall briefs, never a flow's builder or reviewer. Read as an ordinary agent,
    # a firing handed it a build task, it became that task's author, and nobody could then move
    # the task on. Left out here, at the one read every staffing answer derives from, so the pool,
    # the reviewer ladder and the "somebody else could build" test cannot disagree about it.
    from .stalls import HUB_ROLE

    roster = [
        (row.name, row.runner_id)
        for row in await facts.agents(project_id)
        if row.lifecycle != "archived" and (row.config or {}).get("hub_role") != HUB_ROLE
    ]
    return [
        AgentAvailability(
            name=name,
            has_runner=runner_id is not None,
            running=name in running_agents,
            held=name in held_agents,
            holdings=tuple(holdings_by_agent.get(name, ())),
        )
        for name, runner_id in roster
    ]


async def _agents_that_are_free(
    session: AsyncSession, project_id: str, facts: "Optional[FiringFacts]" = None
) -> "list[str]":
    """Design D4 rung 2's "free": **not running** *and* **holding no work anything will move**, in
    queue-stable order.

    Both facts already existed and neither alone is enough. Not-running by itself was rejected in
    D4 because an agent can hold three assigned tasks and be idle between turns, which is the
    pile-up the operator named as the thing to avoid; holding-no-task by itself would pick an agent
    mid-turn and `schedule_agent` would refuse the second start.

    **An assigned live task holds its assignee only while something will move it**
    (`a-task-nothing-will-move-holds-nobody`, design D1). Two things in the Hub move a task on
    their own: a loop that has not ended, whose firing walks every live task carrying its
    `loop_id`; and a turn queued for the assignee naming the task, within the hop budget
    (`task_attendance().has_turn`). A running turn needs no arm of its own, because a
    running assignee is excluded by `running` whatever it holds. Anything else -- the assignee
    field, the status, a plain job, an operator who might get round to it -- moves nothing, and a
    task nothing will move used to withdraw its assignee from every flow in the project until
    somebody other than a flow moved it: D4's pile-up guard, reading a queue nothing will serve.

    "Not ended" is `ending_state IS NULL` **and** `archived_at IS NULL` (design D2): the operator's
    `POST /jobs/{id}/archive` retires a looping job without ending its loop. A **paused** loop
    still holds, because re-enabling it briefs the assignee on the task again. Membership in the
    set of live loop ids, not an outer join on `Loop`, so a `loop_id` naming no row holds nobody
    rather than reading its missing `ending_state` as "not ended".

    **The roster and the pool differ on purpose** (design D5). The roster's "active task" count
    (`api/v1/agents.py`) answers *what does this agent hold*, which is still every live task. This
    answers *may a flow give this agent work*. They were never the same question, so the roster's
    `LIVE_STATUSES` is read here only as the band a holding must be in, not as the whole test.
    The running half still reads the query `schedule_agent` and `_loop_agent_busy_reason` read,
    so a third opinion about whether an agent can take a turn cannot appear here.

    Archived agents are excluded for the reason `trigger_agent_directly` refuses one: nothing runs
    an archived agent. **Agents with no bound runner are excluded for the same reason and are the
    same kind of fact** (task 4.3): `trigger_agent_directly` refuses to spawn one, so selecting it
    would turn a staffing question into a launch failure one step later -- a firing that reports
    "could not staff this step" is telling the operator something they can act on, and a firing that
    dies trying to spawn a runnerless agent is not. Unavailable, never an error path.

    Ordered by name so a project with two free agents picks the same one twice. The proposal
    requires a firing to select "a task and an agent, both deterministically", and "whichever row
    the database returned first" is not that.

    **A held agent counts as running here** (`a-spent-allowance-holds-the-queue`, D6). After a
    refusal on usage grounds `schedule_agent` refuses its start just as it refuses a running
    agent's, so leaving the hold out of this half would be that third opinion. That change moved
    only this half; which tasks make an agent unavailable is the reachability paragraph above.

    Re-expressed at group 1 of `an-unstaffed-review-names-its-holders` as the projection over
    `_roster_availability`'s one read, rather than a second, independently maintained set of
    queries -- the two must never be able to disagree about who is free.
    """
    return [
        record.name
        for record in await _roster_availability(session, project_id, facts)
        if record.has_runner
        and not record.running
        and not record.held
        and not any(h.reachable for h in record.holdings)
    ]


async def _agents_a_loop_may_staff(
    session: AsyncSession, loop: Loop, facts: "Optional[FiringFacts]" = None
) -> "list[str]":
    """Which of `_agents_that_are_free`'s pool a loop's firing may draw *fresh* work from
    (design D1, D2). A narrowing over availability, computed here and nowhere else, so the rule
    cannot drift between the busy guard and the walk that reads it.

    **For a documentless loop the pool is empty, not `{job.agent}`** (design D2). The job's own
    agent never comes from this pool: `decide_firing`'s ordinary-work arm reaches it through its
    own default-agent branch, tested against `running`/`held_agents`/`taken` and deliberately not
    against a pool -- naming it here as well would offer it through two tests that could disagree.
    A single-agent project still reaches the general refusal with no branch of its own.

    A loop that declares a specification document is a flow (`agent-flows:13`, design D7) and
    draws the project's pool, **less the agents its document names to judge work** (F767): the
    ladder will not substitute for a named reviewer, and an agent that built a task is excluded
    from reviewing it, so handing the reviewer fresh work made that task unreviewable by
    construction. The reviewer is withheld only while somebody else could take the work -- a
    pool that would shrink to nothing keeps them, since a flow with no builder is not a flow.

    *Why not a parameter on `_agents_that_are_free` instead:* that function answers a question
    about a **project** and knows nothing about loops (its own docstring, design D5); filtering
    inline at each of its callers would let the rule drift between them.
    """
    if loop.spec_document_id is None:
        return []
    facts = facts or FiringFacts(session)
    free = (
        await _agents_a_flow_may_offer_in_parallel(loop.project_id, facts)
        if await facts.profiles_run_in_parallel(loop.project_id)
        else await _agents_that_are_free(session, loop.project_id, facts)
    )
    withheld = await _agents_withheld_from_fresh_work(session, loop, facts)
    build = await facts.build_of_loop(loop)
    return [name for name in free if _pool_admits(name, withheld, build)]


async def _agents_a_flow_may_offer_in_parallel(
    project_id: str, facts: "FiringFacts"
) -> "list[str]":
    """A flow's pool while the project's switch is on (`one-profile-runs-many-turns-at-once-on-
    different-tasks`, FR-4): every agent with a runner that no provider hold stops, in name order.

    `_agents_that_are_free`'s other two halves, running and holding work, are what one run at a
    time needed: with the switch on a profile starts a turn per task beside the ones it is running
    (FR-2), so neither stops an offer. A hold still does, because it stops every new start (D5).
    """
    return [
        record.name
        for record in await facts.roster(project_id)
        if record.has_runner and not record.held
    ]


async def _loop_task_an_idle_assignee_could_resume(
    session: AsyncSession, loop: Loop, facts: "Optional[FiringFacts]" = None
) -> bool:
    """Whether `decide_firing`'s resumption arm would brief somebody on one of *loop*'s tasks now
    (F1171): an open, startable task of ordinary work whose assignee is idle and unattended on it.

    "Idle" is `_agents_that_are_free`'s test with the assignee's holdings **in this loop** left
    out: this loop's walk is what would move them, and the task it would move is one of them. A
    holding another live loop or a queued turn will move still speaks for the agent, as it does
    everywhere else. The task-level half mirrors the walk's own refusals -- a turn already on the
    task, input for the pair refused or abandoned -- so the guard does not let through a firing
    the walk would then select nothing for.
    """
    facts = facts or FiringFacts(session)
    idle = {
        record.name
        for record in await _roster_availability(session, loop.project_id, facts)
        if record.has_runner
        and not record.running
        and not record.held
        and not any(h.reachable and h.loop_id != loop.id for h in record.holdings)
    }
    if not idle:
        return False
    held = await facts.running_tasks(loop.project_id)
    attendance = await facts.attendance(loop.project_id)
    for task in await facts.loop_candidates(loop):
        agent = task.assignee
        if (
            agent not in idle
            or task.status in REVIEWABLE_LOOP_TASK_STATUSES
            or task.status in WITH_REVIEWER_LOOP_TASK_STATUSES
            or task.id in held
            or attendance.attends(task.id, agent)
            or attendance.refusal(task.id, agent) is not None
            or attendance.abandonment(task.id, agent) is not None
        ):
            continue
        startable, _refusal = await candidate_is_startable(session, task, facts)
        if startable:
            return True
    return False


def _builder_is_a_preference(task: Task, build: Any) -> bool:
    """Whether *task*'s document let somebody else start it when its builder is busy: recorded per
    task by `builds.cover_tasks`. Absent means the builder is required, as it always was."""
    people = build.people if build is not None and isinstance(build.people, dict) else {}
    entry = (people.get("tasks") or {}).get(task.spec_task_key or "") or {}
    return bool(entry.get("preferred"))


def _free_of_the_build(
    free: "list[str]", taken: "Set[str]", read_only: "Set[str]", build_workers: "Set[str]"
) -> Optional[str]:
    """A free agent nobody spoke for who holds and is named for none of the build's open tasks."""
    return next(
        (n for n in free if n not in taken and n not in read_only and n not in build_workers),
        None,
    )


def _pool_admits(name: str, withheld: "Set[str]", build: Any) -> bool:
    """Whether a flow's pool may hold *name* when free: not a judge withheld from fresh work, and
    among a build's builders where it lists any (`the-flow-staffs-the-builds-people`): T3 of
    2026-10-27 went to the free Architect because this pool knew no list of builders."""
    if name in withheld:
        return False
    return build is None or not build.builders or name in build.builders


async def _agents_withheld_from_fresh_work(
    session: AsyncSession, loop: Loop, facts: "Optional[FiringFacts]" = None
) -> "set[str]":
    """The agents a flow's document names to judge work, while somebody else could build (F767).

    Asked by both ways fresh work reaches an agent -- the recruitment pool above and
    `decide_firing`'s default-agent arm (F864: a flow whose `agent` is also its `reviewer`) -- so
    the rule has one home. Empty for a documentless loop, and empty when withholding the judges
    would leave nobody who could build: somebody besides a judge must have a runner, now or later,
    judged against the roster and not the free list, so a busy builder is waited for. A build's
    list of builders and a read-only agent rule somebody out of that (F1102): the pool would never
    hand them the work, so holding the judge back for them only stalled the flow. Where a build
    records who checks its open tasks, that record replaces the document's names (F1103): a judge
    the dialog replaced judges nothing here and is free to build.
    """
    if loop.spec_document_id is None:
        return set()
    from .builds import recorded_checkers

    facts = facts or FiringFacts(session)
    build = await facts.build_of_loop(loop)
    recorded = recorded_checkers(
        build, [t for t in await facts.loop_candidates(loop) if t.build_id]
    )
    judges = (
        recorded
        if recorded is not None
        else set(await facts.named_reviewers(loop.project_id, loop.spec_document_id))
    )
    if not judges:
        return set()
    for record in await facts.roster(loop.project_id):
        if (
            record.has_runner
            and _pool_admits(record.name, judges, build)
            and not await facts.is_read_only(loop.project_id, record.name)
        ):
            return judges
    return set()


async def _default_builder_must_check(
    task: Task,
    build: Any,
    default_builder: str,
    withheld_judges: "Set[str]",
    facts: "FiringFacts",
) -> bool:
    """Whether *task*'s review needs the build's default builder, while the pool could build it.

    The build's record of who checks the task decides, so a dialog choice counts as a document's
    does; a task the record does not list falls back to the judges its document names. The default
    steps aside only for somebody the pool would take by its own rule, judged against the roster so
    a busy builder is waited for. With nobody, it builds and the review's stall says why (F767's
    reason: a flow with no builder is not a flow)."""
    from .builds import checker_of

    recorded = checker_of(build, task)
    needed = (
        default_builder in withheld_judges if recorded is None else (recorded[0] == default_builder)
    )
    if not needed:
        return False
    for record in await facts.roster(build.project_id):
        if (
            record.has_runner
            and record.name != default_builder
            and _pool_admits(record.name, withheld_judges, build)
            and not await facts.is_read_only(build.project_id, record.name)
        ):
            return True
    return False


#: Design D2/D3's rung-3 prefix (task 2.3, R8) -- "reviewer", not the pre-REV "nobody is free.",
#: because rung 3 is reached only while resolving a reviewer, never for ordinary work.
_RUNG_3_PREFIX = "could not staff this step: no reviewer is free. "
#: Appended once, only when at least one named agent took the booked clause (task 2.3, R8-4):
#: rejecting a task frees nobody where nothing in the sentence names a booked agent.
_RUNG_3_REJECT = " Rejecting booked tasks that are no longer wanted can free their agents."
#: Design D2/D3's 500-character bound on a rung-3 reason (task 2.4), enforced here as well as at
#: the model (`fit_error_summary`) so an over-long reason is refused loudly rather than silently
#: truncated.
_RUNG_3_REASON_BOUND = 500


def _capitalize_first(text: str) -> str:
    """`s[:1].upper() + s[1:]` (task 2.3, R8-3) -- `own_review_remedy` returns a lowercase sentence
    for `under_review`, and placed after rung 3's ". " it would start a sentence in lowercase."""
    return text[:1].upper() + text[1:]


def _rung_3_clause_kind(record: AgentAvailability, exclude: "Mapping[str, str]") -> str:
    """Which of rung 3's five clauses *record* takes, by precedence (task 2.3, R8-1): excluded, no
    runner, held, booked, running. Independent of the booked clause's own fit (2.4) -- which
    holdings are named may shrink, but never which clause an agent takes."""
    if record.name in exclude:
        return "excluded"
    if not record.has_runner:
        return "no_runner"
    if record.held:
        return "held"
    if any(holding.reachable for holding in record.holdings):
        return "booked"
    return "running"


def _rung_3_booked_clause(name: str, reachable: "Sequence[Holding]", *, limit: int) -> str:
    """`"{name} is booked for {id} (status), ... and N more"` (task 2.3, R8) -- *limit* tasks named
    by id, in the order `_roster_availability` already holds them (by task id), the rest counted."""
    shown = reachable[:limit]
    named = ", ".join(
        f"{holding.display_id or holding.task_id} ({holding.status})" for holding in shown
    )
    remaining = len(reachable) - len(shown)
    if remaining > 0:
        named = f"{named} and {remaining} more"
    return f"{name} is booked for {named}"


def _rung_3_clause_text(
    record: AgentAvailability, exclude: "Mapping[str, str]", kind: str, *, booked_limit: int = 3
) -> str:
    if kind == "excluded":
        return f"{record.name} {exclude[record.name]}"
    if kind == "no_runner":
        return f"{record.name} has no runner bound"
    if kind == "held":
        return f"{record.name} is waiting for its provider's usage limit to reset"
    if kind == "booked":
        reachable = [holding for holding in record.holdings if holding.reachable]
        return _rung_3_booked_clause(record.name, reachable, limit=booked_limit)
    return f"{record.name} is running a turn"


def _rung_3_tail(remaining_kinds: "Sequence[str]") -> str:
    """ "; and N more agents are excluded, busy or unbound" (task 2.4, R3), or its held variant
    (task 2.4, R8) when at least one agent left to the tail took the held clause -- otherwise the
    hold would be named nowhere, breaking `agent-flows`' shipped SHALL."""
    if not remaining_kinds:
        return ""
    n = len(remaining_kinds)
    if "held" in remaining_kinds:
        return f"; and {n} more agents are excluded, busy, waiting for a usage limit or unbound"
    return f"; and {n} more agents are excluded, busy or unbound"


def _rung_3_join(
    remedy: str, texts: "Sequence[str]", remaining_kinds: "Sequence[str]", *, booked: bool
) -> str:
    """The join, written out because R6-8 found the last one nobody concatenated (task 2.3, R8):
    `PREFIX + "; ".join(clauses [+ tail]) + ". " + capitalize_first(remedy) + (REJECT if any
    record took the booked clause else "")`."""
    return (
        _RUNG_3_PREFIX
        + "; ".join(texts)
        + _rung_3_tail(remaining_kinds)
        + ". "
        + remedy
        + (_RUNG_3_REJECT if booked else "")
    )


def _rung_3_reason(
    task: Task,
    availability: "Sequence[AgentAvailability]",
    exclude: "Mapping[str, str]",
    pool: "Optional[set[str]]" = None,
) -> str:
    """Design D2/D3's rung-3 sentence, bound to `_RUNG_3_REASON_BOUND` characters (tasks 2.3, 2.4).

    Pure over `_roster_availability`'s one read (design D1) -- nothing here queries again, which is
    what `test_resolve_reviewer_reads_the_roster_once` pins.
    """
    remedy = _capitalize_first(own_review_remedy(task))
    if pool is not None:
        # A build's reviewers are the only agents that could take this (rung 2 skips the rest), so
        # only they are named as busy; an agent outside the pool is not a reviewer who is busy.
        names = ", ".join(sorted(pool))
        availability = [record for record in availability if record.name in pool]
        remedy = f"Only the build's reviewers [{names}] can take it. {remedy}"
        if not availability:
            return (
                f"{_RUNG_3_PREFIX}None of the build's reviewers [{names}] is on the project's "
                f"roster. {remedy}"
            )
    if not availability:
        # Task 2.3, R8: no "; ".join of an empty clause list, and no REJECT -- rejecting a task
        # frees nobody when nobody is on the roster to free.
        return f"{_RUNG_3_PREFIX}The project has no agent on its roster. {remedy}"

    kinds = [_rung_3_clause_kind(record, exclude) for record in availability]

    full_texts = [
        _rung_3_clause_text(record, exclude, kind, booked_limit=3)
        for record, kind in zip(availability, kinds, strict=True)
    ]
    full = _rung_3_join(remedy, full_texts, (), booked="booked" in kinds)
    if len(full) <= _RUNG_3_REASON_BOUND:
        return full

    # Over budget (task 2.4): add clauses in name order, retrying a booked clause at two named
    # tasks then one before giving up on that agent's own clause and leaving it, and every agent
    # after it (already in name order), to the tail.
    included: "list[str]" = []
    booked_present = False
    for index, (record, kind) in enumerate(zip(availability, kinds, strict=True)):
        remaining_after = kinds[index + 1 :]
        limits = (3, 2, 1) if kind == "booked" else (3,)
        placed = False
        for limit in limits:
            text = _rung_3_clause_text(record, exclude, kind, booked_limit=limit)
            trial_booked = booked_present or kind == "booked"
            candidate = _rung_3_join(
                remedy, included + [text], remaining_after, booked=trial_booked
            )
            if len(candidate) <= _RUNG_3_REASON_BOUND:
                included.append(text)
                booked_present = trial_booked
                placed = True
                break
        if not placed:
            return _rung_3_join(remedy, included, kinds[index:], booked=booked_present)

    return _rung_3_join(remedy, included, (), booked=booked_present)


async def build_checker_resolution(
    session: AsyncSession, task: Task, project_id: str, facts: "Optional[FiringFacts]"
) -> "Optional[Any]":
    """The checker *task*'s build gives it, as a declaration (`check-goes-to-its-checker`): the
    operator's choice at Build, which may differ from the document's. None where the build does not
    say (`builds.checker_of`), so the document's declaration stands; a resolution with nobody
    declared where the build names no checker for the task, so rung 2 runs. A checker who is not an
    open agent is unresolved, saying so: the check is held, never passed to somebody else."""
    from . import builds, review_turn
    from .db.models import Build

    if not task.build_id:
        return None
    build = (
        await facts.build_by_id(project_id, task.build_id)
        if facts is not None
        else await session.get(Build, task.build_id)
    )
    named = builds.checker_of(build, task)
    if named is None:
        return None
    checker = named[0]
    if not checker:
        return review_turn.ReviewerResolution()
    if facts is not None:
        roster = await facts.agents(project_id)
    else:
        roster = list(
            (await session.execute(select(Agent).where(Agent.project_id == project_id)))
            .scalars()
            .all()
        )
    if any(agent.name == checker and agent.lifecycle != "archived" for agent in roster):
        return review_turn.ReviewerResolution(declared=checker, agent=checker)
    return review_turn.ReviewerResolution(
        declared=checker, unresolved=builds.not_open_reason(task, "checker", checker)
    )


async def resolve_reviewer(
    session: AsyncSession,
    task: Task,
    *,
    project_id: str,
    exclude: "Mapping[str, str]",
    unavailable: "Optional[set[str]]" = None,
    facts: "Optional[FiringFacts]" = None,
) -> ReviewerChoice:
    """Who should take *task*, walking design D4's ladder. `exclude` is who may not (the author).

    ```
       1.  the task's declared reviewer, if it resolves
       1b. a declaration that does NOT resolve  -> surface it; never substitute
       2.  no declaration: any agent not running and holding no work anything will move
       3.  surface: "could not staff this step"
    ```

    **Rung 1b is the rung with an argument behind it.** Silence and a failed declaration are
    different facts. Nobody named a reviewer means the flow may choose freely, and rung 2 runs the
    whole thing with nothing configured -- which is the operator's objection to squad-before-work
    answered. Somebody named a reviewer and the name did not resolve means substituting would tell
    the operator something false about who checked the work, and they are the one who can fix the
    name. `review_turn.resolve_declared_reviewer` shipped taking exactly this position on
    2026-08-24, with the reasoning in its docstring; this **calls it** rather than resolving the
    declaration a second time.

    A declared reviewer that resolves to an excluded agent is rung 1b, not rung 2. The declaration
    named somebody who may not do it, which is a fact about the document rather than about
    availability, and quietly staffing somebody else is the substitution 1b exists to refuse.

    **A single-agent project reaches rung 3 by the general rule**, with no branch of its own: its
    only agent is the author, so it is excluded, rung 2's list comes back empty and rung 3
    surfaces. That was D4's own stated test of whether the ladder was right.

    **`unavailable` is separate from `exclude`, and the separation is the point** (added for group
    5, design D6). Both mean "not this agent", but for opposite reasons and to opposite effect.
    `exclude` is the author: a permanent fact about this task, and a declaration resolving into it
    is rung 1b — the document named somebody who may not do it, and the operator has to fix the
    name. `unavailable` is an agent this same firing has already selected for other work: a fact
    about *this tick* and nothing else. Collapsing the two would tell an operator their document
    named the author when it named a perfectly good reviewer who happened to be busy for ten
    minutes, which is a false statement about the work that outlives the tick that produced it.
    So a declaration resolving into `unavailable` is `rung="deferred"` instead, and rung 2 simply
    walks past those candidates.

    **`exclude` carries each agent's own reason, because it is not always the same reason**
    (design D13, widened at `an-unstaffed-review-names-its-holders` task 2.1 from a bare `set` to a
    `Mapping[str, str]`). The ladder used to hard-code *"is the one that completed this task"* into
    both refusal sentences, which is true only where an agent is recorded as completing the work.
    Where the **operator** completed it, the exclusion is every agent that may have authored the
    work and no agent completed anything -- so the hard-coded clause would state a completion that
    did not happen, and different excluded agents can be excluded for different reasons at once (a
    silent reviewer versus the recorded completer, `run_divergence`'s own three-layer mapping). That
    is not cosmetic: rung 3's sentence is the one `decide_firing` promotes to `stall_reason` and
    `_emit_review_unstaffed` broadcasts, so it is the whole of what the operator is shown in place of
    the queue's status histogram. A change whose entire subject is telling the operator a fact about
    the task cannot ship that fact in a sentence that is untrue.

    The clause and not the whole sentence: the ladder owns its own vocabulary -- rung 1b's *"the
    flow will not substitute somebody else for a named reviewer"* is the ladder's argument, not the
    caller's -- and letting callers compose the reasons would let two of them drift into two
    accounts of the same rung.
    """
    from . import review_turn
    from .agent_profiles import widen_to_profiles

    unavailable = unavailable or set()
    # Excluded by profile, not by name (FR-9): an author's profile and every name folded into it
    # may not review it, each told which profile it shares with the author.
    exclude = await widen_to_profiles(session, project_id, exclude)

    resolution = await build_checker_resolution(session, task, project_id, facts)
    if resolution is None:
        resolution = await review_turn.resolve_declared_reviewer(
            session,
            project_id=project_id,
            task=task,
            roster=await facts.agents(project_id) if facts is not None else None,
        )
    if resolution.declared:
        if resolution.agent and resolution.agent in unavailable and resolution.agent not in exclude:
            return ReviewerChoice(
                rung="deferred",
                reason=(
                    f"{resolution.agent} is this task's declared reviewer and is already taken by "
                    f"this firing. Nothing is wrong and nothing needs doing -- the next firing "
                    f"picks it up."
                ),
            )
        if resolution.agent and resolution.agent not in exclude:
            return ReviewerChoice(agent=resolution.agent, rung="declared")
        if resolution.agent:
            return ReviewerChoice(
                rung="unresolved",
                reason=(
                    f"This task names {resolution.declared!r} as its reviewer, and that agent "
                    f"{exclude[resolution.agent]}. Naming a different reviewer, or reviewing "
                    f"it yourself, is the way forward -- the flow will not substitute somebody "
                    f"else for a named reviewer."
                ),
            )
        return ReviewerChoice(rung="unresolved", reason=resolution.unresolved)

    # One read for both rung 2's pool and rung 3's naming below (design D1, group 1's whole
    # point) -- never `_agents_that_are_free` here, which would take its own, independent read of
    # the same tables and let the two drift.
    availability = await _roster_availability(session, project_id, facts)
    # A build's reviewer pool narrows rung 2 (`the-flow-staffs-the-builds-people`); a declaration
    # above still wins, and an empty pool means any free agent, as before.
    pool: "Optional[set[str]]" = None
    if task.build_id:
        from .db.models import Build

        build = (
            await facts.build_by_id(project_id, task.build_id)
            if facts is not None
            else await session.get(Build, task.build_id)
        )
        if build is not None and build.reviewers:
            pool = set(build.reviewers)

    only_taken = False
    for record in availability:
        if not (
            record.has_runner
            and not record.running
            and not record.held
            and not any(h.reachable for h in record.holdings)
        ):
            continue
        if record.name in exclude:
            continue
        if pool is not None and record.name not in pool:
            continue
        if record.name in unavailable:
            # Eligible in every way that lasts, and merely spoken for by this same firing. Held so
            # rung 3 below can tell the difference.
            only_taken = True
            continue
        return ReviewerChoice(agent=record.name, rung="available")

    if only_taken:
        # **Not rung 3.** Rung 3 tells the operator to add an agent, free one, or fix a name --
        # remedies for a queue that cannot be staffed. A firing that simply used up the free agents
        # on earlier selections has none of those problems, and surfacing one would be a false
        # alarm on exactly the flows that are working hardest: the wider the firing, the more often
        # it would fire. The next tick finds these agents again.
        return ReviewerChoice(
            rung="deferred",
            reason=(
                "every agent that could review this is already taken by this firing. Nothing is "
                "wrong and nothing needs doing -- the next firing picks it up."
            ),
        )

    return ReviewerChoice(
        rung="unstaffed", reason=_rung_3_reason(task, availability, exclude, pool)
    )


@dataclass(frozen=True)
class FiringDecision:
    """The single answer to *what should this firing do* (`loop-notices-and-reacts` design D3).

    Before this, that answer was spread across `_do_fire_job` in a shape only it could read, and
    the board re-derived what it needed. Two derivations read by two callers is the drift the
    codebase has been bitten by three times -- and the board must be able to say *why* a loop is
    doing nothing from the same computation that decided it, rather than from a guess about it.

    **Room for a fourth answer is left deliberately** (D3). The flow adds *"fire a different agent
    for this task"*, and it needs no new `kind`: group 2 made the agent a property of each
    `LoopSelection`, so a reviewer is a selection whose agent differs from the job's. The fourth
    answer is therefore already expressible here, which is most of what
    `loop-becomes-a-flow` needs from this change.
    """

    kind: str
    #: What to run. Non-empty exactly when `kind` is `DECISION_CLAIM`.
    selections: "tuple[LoopSelection, ...]" = ()
    #: Why the firing is refused, naming what is being waited on. Set exactly when `kind` is
    #: `DECISION_STALLED`, and carried to the board so its label can say the same thing.
    stall_reason: Optional[str] = None
    #: `(task_id, reason)` for every reviewable candidate this firing could not staff (design D4
    #: rung 3). Independent of `kind`: a firing that goes on to claim other work still has to
    #: surface a review it could not staff, or the operator never learns that the queue has
    #: finished work nobody can take.
    unstaffed: "tuple[tuple[str, str], ...]" = ()
    #: `(task_id, agent)` for every candidate **this firing cannot staff anybody onto**, because
    #: that agent already holds it (finding F23). Not selectable by this firing -- `schedule_agent`
    #: would refuse a second turn for that agent -- and still the loop's current work, which is the
    #: distinction that made this a defect.
    #:
    #: `decide_firing` has two callers asking two different questions: the firing asks *"what can I
    #: start"* and the board asks *"what is this loop working on"*. Skipping a busy agent's task
    #: answers only the first, and answering only the first made a flow running three agents report
    #: `current_tasks: []` and `"loop queue is stalled"` -- measured live, on the first firing of a
    #: real flow. The busier the flow, the more certainly it reported as stalled.
    #:
    #: **Private, and named for what it means** (`one-answer-to-what-is-happening`, D9). It was
    #: `in_flight`, a public field on a frozen dataclass, and "in flight" reads as *"this is
    #: running"* -- which it is not. An `under_review` task with an assignee is appended here
    #: unconditionally and deliberately (F23, F45), so a verdict-less review stays visible; the
    #: board then rendered it as its reviewer being mid-turn, with no run anywhere in the database
    #: (F63). One word carrying two meanings, and any consumer could pick it up and read it as
    #: either. `task_attribution.staffing_from_decision` is now its only reader outside this
    #: module, and `test_task_attribution.py` scans the source to keep that true.
    _cannot_staff: "tuple[tuple[str, str], ...]" = ()
    #: `(task_id, reason)` for every candidate whose agent resolved but was **already selected by
    #: this same firing** (design D6). Recorded rather than dropped silently, which is the whole of
    #: what D6 asks for: without it the second selection would reach `schedule_agent`, be refused
    #: with *"agent is already running"*, and vanish with no record that the firing ever wanted it.
    #:
    #: **Deliberately not an event, and not a stall.** A flow with more ready work than agents
    #: defers on every tick forever by design, and emitting for that would bury `review_unstaffed`
    #: — the one that genuinely needs the operator — under the healthy case, which is precisely the
    #: burying `loop-notices-and-reacts` design D6 exists to stop. Nothing is wrong here and the
    #: next tick resolves it, so this is carried for tests and the log and no further.
    deferred: "tuple[tuple[str, str], ...]" = ()
    #: `(task_id, wait)` for every completed task whose review waits for its check run
    #: (`project_checks.ReviewWait`, `checks-run-before-anyone-reviews` D6). Each is also in
    #: `deferred`, with the wait's sentence. The decision writes nothing, so the *firing* acts on
    #: these: a run is requested where none is current, and a task its own failure failed is
    #: returned to its builder (D7's backstop). A firing waiting only on these is not a stall.
    checks_waits: "tuple[tuple[str, Any], ...]" = ()
    #: Completed tasks of a flow-driven Fast build whose checks have passed (or that have none):
    #: the firing approves each, as the flow, instead of staging a review
    #: (`a-build-has-a-driver-a-level-and-its-people`, D4). The decision writes nothing, so the
    #: firing acts on these; a firing with only these to do is not a stall.
    approvals: "tuple[str, ...]" = ()


async def decide_firing(
    session: AsyncSession,
    loop: Loop,
    *,
    default_agent: str,
    facts: "Optional[FiringFacts]" = None,
) -> FiringDecision:
    """Decide what this firing does, in one walk of the queue.

    *facts* is the project-wide reads this decision shares with others (`FiringFacts`, design D6
    of `the-app-stays-responsive-while-agents-run`): the board passes one holder for every loop it
    labels. Given none, the decision makes its own, so its several askers still read each once.

    **Set-valued as of `loop-becomes-a-flow` group 5 (design D5).** The walk used to return on its
    first staffable candidate; it now runs to the end of the queue and accumulates, so a firing
    starts every task whose dependencies are met and for which an agent resolved. There is no cap
    and no setting — the bound is the graph the operator approved and the agents they have, which
    is D5's whole position: the operator starts parallelism at spec time, by decomposing into
    independent work, not by turning a dial afterwards.

    Two invariants the accumulation has to keep, and one it deliberately does not. It keeps
    `_loop_queue_order`'s ordering, so a rerun pairs the same tasks with the same agents; and it
    keeps design D6, one agent to one task per firing, in `taken`. It does **not** promise that a
    ready task is started — running out of free agents is the bound working, not a failure, and
    such a task is simply left untouched for the next tick.

    Replaces a real inefficiency as well as a structural one: `_do_fire_job` used to call
    `_first_startable_candidate` **twice** on a stalled queue -- once through `_claim_loop_task`
    to find nothing, then again inside `_loop_stall_reason` to find out why -- so the whole
    dependency-gate walk ran a second time to produce a sentence.

    **This is also the seam `loop-becomes-a-flow` group 4 extends.** Group 2 of that change put a
    short-lived `_select_for_firing` here to pair each claimed task with an agent; this function
    absorbed it rather than wrapping it, because "which tasks" and "who works them" are two halves
    of one decision and splitting them would leave the reviewer ladder deciding in a place the
    firing decision could not see. `default_agent` is design D2's default — the job's own agent,
    used when nothing says otherwise.

    The three answers are `agent-loops`' own three queue states, and the order matters. A queue
    that has never been filled and one that has drained both reach `DECISION_PROCEED_EMPTY`: the
    agent's job is to fill it, and whether a *drained* queue should stop firing at all is
    `_loop_stop_reason`'s question, asked earlier and separately.
    """
    from .task_transition_service import assignee_produced_the_work, review_exclusions

    gated: "list[tuple[Task, dependency_gate.DependencyRefusal]]" = []
    unstaffed: "list[tuple[str, str]]" = []
    deferred: "list[tuple[str, str]]" = []
    in_flight: "list[tuple[str, str]]" = []
    checks_waits: "list[tuple[str, Any]]" = []
    approvals: "list[str]" = []
    selections: "list[LoopSelection]" = []
    # The tasks a documentless loop finished and will not review (design D5). Not `unstaffed`:
    # nothing here failed to be staffed, and the walk did not try. It is carried out of the walk
    # only so the stall sentence can name the operator's landing action instead of falling to
    # `_stall_reason_from_walk`'s "no claimable task among 1 open (1 completed)" -- the sentence
    # this change removes for flows and would otherwise re-earn for loops on the same day.
    awaiting_landing: "list[str]" = []
    # Design D6, and the only mutable state the walk carries. An agent selected twice in one firing
    # would be started twice concurrently; `schedule_agent` refuses the second and drops it without
    # a word, so the collision is decided here where it can be recorded instead.
    taken: "Set[str]" = set()
    # The in-flight rows that are not actually being worked (finding F154). Recorded by the review
    # arm, which is the only place the question is asked, and read once when the decision is
    # chosen -- never re-derived there. The ordinary-work arm's rows are never members: it records
    # in flight only where `held` names a turn on the task or the assignee is mid-turn, and its
    # second form is agent-level, so a run carrying no `task_id` still counts there and must keep
    # counting. Re-asking a per-task predicate at the decision would silently drop exactly those.
    surfaced_rows: "Set[str]" = set()

    # Both asked once, before the walk. `_agents_that_are_free` excludes agents that are running a
    # turn *or* holding work something will move, which is right for staffing something new and
    # wrong for resuming something already staffed: a task's own assignee is, by construction,
    # holding work this very walk will move — itself. So resumption consults `running` directly
    # (design D12 step 1) and only fresh work draws from `free`. `_agents_a_loop_may_staff`
    # narrows that pool to empty for a documentless loop (design D1, D2) — resumption is untouched
    # because it never reads `free` at all.
    facts = facts or FiringFacts(session)
    # **A lead-driven build's loop selects no work** (slice D, D6): its lead hands the work out and
    # the firing only briefs it (`JobScheduler._build_firing`). Its tasks are the lead's to move,
    # so the board reads them as attended -- held where somebody holds them -- and never as a
    # stall the mender is woken for.
    lead_build = await facts.build_of_loop(loop)
    # A finished build has no lead left to brief, so what its queue still holds is the flow's (F1113).
    if lead_build is not None and lead_build.driver == "lead" and lead_build.state != "finished":
        return FiringDecision(
            kind=DECISION_IN_FLIGHT,
            _cannot_staff=tuple(
                (task.id, task.assignee)
                for task in await facts.loop_candidates(loop)
                if task.assignee
            ),
        )
    free = await _agents_a_loop_may_staff(session, loop, facts)
    # The default agent is a judge the flow names (F864): the pool withholds judges, and so must
    # the arm that offers the job's own agent first, or one agent builds what it must then review.
    withheld_judges = await _agents_withheld_from_fresh_work(session, loop, facts)
    default_withheld = default_agent in withheld_judges
    # A build's flow gives fresh work to its builders only, its job's own agent included (slice D):
    # an operator who chose another agent for the flow did not add it to the builders.
    build = await facts.build_of_loop(loop)
    if build is not None and build.builders and default_agent not in build.builders:
        default_withheld = True
    # The build's default builder, kept apart from `builders` in its people (F1092). A filled list
    # is the wider choice and stands; with none, the default is who every unnamed task is held for.
    build_default = (
        (build.people.get("builder") or None)
        if build is not None and not build.builders and isinstance(build.people, dict)
        else None
    )
    # Agents that hold no task's work (F425): the dispatch refuses a read-only agent's work turn,
    # so staffing one would stage a step that cannot start. Narrows only fresh work below -- the
    # pool and the job's own default -- never the reviewer ladder, because reviewing is what a
    # read-only agent is for.
    read_only = {
        name
        for name in {*free, default_agent}
        if name and await facts.is_read_only(loop.project_id, name)
    }
    # **While the project's switch is on, a flow's running agent is not a busy one**
    # (`one-profile-runs-many-turns-at-once-on-different-tasks`, FR-4): it starts a turn per task
    # beside the ones it runs, so being mid-turn stops no offer, and one firing may give one agent
    # several tasks -- `taken` defers nobody's work but a review's. What still stops an offer is a
    # turn on that very task (`held`, `attendance`) and a provider hold (`held_agents`). A
    # documentless loop is one agent's one queue and keeps one turn at a time.
    parallel = loop.spec_document_id is not None and await facts.profiles_run_in_parallel(
        loop.project_id
    )
    running = set() if parallel else await facts.running_agents(loop.project_id)
    # The per-task counterpart of `running`, for design D8's refusal. Asked once before the walk
    # for the same two reasons the line above is: a wide firing asks it about several candidates,
    # and asking it per candidate would make this a third place the question is asked.
    held = await facts.running_tasks(loop.project_id)
    # The same question one band wider, and asked for the opposite purpose (finding F154). `held`
    # answers *may a turn start on this checkout*, so it counts only running turns; this answers
    # *is this agent on this task*, by pair, so it also counts a turn that is staffed and still
    # queued within the hop budget, and separates input whose delivery was refused. A review
    # already in `under_review` cannot be staffed onto anybody, so its assignee is the only thing
    # left to check -- and an assignee is a record of who holds a task, never evidence that a turn
    # exists (F370, F371, F368).
    attendance = await facts.attendance(loop.project_id)
    # Agents whose provider refused their last turn on usage grounds (`a-spent-allowance-holds-the-
    # queue`, D6). `schedule_agent` will start nothing for them before the reset, so briefing them
    # again only piles up queued input. Kept apart from `running` on purpose: a held agent has no
    # run, so the running arm's agent-level exception (a run carrying no `task_id`) does not reach
    # it, and its assigned task is in flight only where input naming it is queued for it. Asked
    # per task (`facts.held_for`): a hold is on one CLI, and a task whose builder entry is on
    # another is still offered (FR-11).
    # Design D7: the complement of the roster filter, which drops archived agents and so cannot
    # say which of a task's holders are among them.
    archived_agents = await facts.archived_agents(loop.project_id)
    default_taken = False

    # **A send-back goes first** (F1112): its author is its builder, and work of the build's own
    # that came back must not wait behind a fix task the Hub filed. Stable, so nothing else moves.
    candidates = sorted(
        await facts.loop_candidates(loop),
        key=lambda t: 0 if t.build_id and t.status == "revision_needed" else 1,
    )
    # Who the build still needs, whom a fix task should not take (F1112).
    build_workers = {
        name
        for t in candidates
        if t.build_id and t.status not in TERMINAL_FOR_BINDING
        for name in (t.assignee, t.builder)
        if name
    }
    for task in candidates:
        # Set by the `WITH_REVIEWER` branch only; declared here so the arms below can read it
        # unconditionally rather than each guarding on which branch ran.
        wedged_review = False
        startable, refusal = await candidate_is_startable(session, task, facts)
        if not startable:
            assert refusal is not None  # only the gated branch reports not-startable
            gated.append((task, refusal))
            continue

        if task.status in WITH_REVIEWER_LOOP_TASK_STATUSES:
            # A reviewer already holds this (finding F45). Staffable by nobody: the reviewer
            # finishes it, or the operator resolves it from `under_review`'s three exits.
            #
            # **Tested before the ordinary/review split, not inside it, because it belongs to
            # neither.** `under_review` is absent from `REVIEWABLE_LOOP_TASK_STATUSES`, so without
            # this branch the walk would fall into the *ordinary work* arm below, find the
            # reviewer sitting in `assignee`, and re-staff the review as though it were
            # implementation -- firing the reviewer into its own worktree with no checkout of the
            # commit under review, which is finding F10 arriving by a new route.
            #
            # Recorded as in-flight rather than skipped, for finding F23's reason: a bare
            # `continue` removes the row from the board, and a flow whose reviews are all running
            # would read as having nothing to do. It is also what makes a review that ended
            # without a verdict *visible* -- the task stays here with its reviewer named, which is
            # a stall the operator can see and act on, where F45 was a spend loop they could not.
            #
            # **Unless the reviewer it names is the author** (finding F70). A task moved into
            # `under_review` without being reassigned satisfies every word above and none of its
            # meaning: nobody is reviewing it, the exits are offered to nobody, and
            # `_agents_that_are_free` counts the author busy on it forever -- costing the project a
            # reviewer for every *other* task too, silently. `_guard_reviewer_is_not_the_author`
            # now refuses the edge that creates this, so no new row can arrive here; rows already
            # wedged before that guard existed, or written straight into the status, still can.
            #
            # Recovered rather than merely reported, and through the ladder rather than by falling
            # through to the ordinary-work arm below -- that arm would find the author in
            # `assignee` and re-staff the review as implementation, which is F10 arriving by the
            # new route this branch's own comment warns about. `wedged_review` carries the decision
            # past that arm to the ladder, which excludes the author by construction.
            #
            # **And who produced the work is read from the completion only where one names an
            # agent** (F142). A completion the operator recorded names nobody, so a predicate keyed
            # on it alone reports such a task as held by a reviewer -- the exact false statement
            # this branch exists to prevent, one case over. Measured live: an operator who moved a
            # stuck task to `under_review` by hand, following the only route the lifecycle offers
            # them, produced precisely that, and the task sat there with its author named as its
            # reviewer forever.
            #
            # **`agents_that_worked` and never `agents_that_may_have_authored`.** The wider set is
            # what the *exclusion* needs; here the question is whether the assignee is one of the
            # agents that produced the work, and an assignee counted as a producer by definition
            # answers yes for every task that has one -- so every review genuinely in progress
            # would be reported as one nobody is doing. The bound runs answer yes very nearly as
            # often, since a staffed reviewer's own run is bound to the task it is inspecting. A
            # legitimately staffed reviewer is absent from the **transitions**, and that absence is
            # the whole of what carries the distinction.
            #
            # **Plus the evidence authors** (F167). Where the operator walked every edge, the
            # transitions name nobody and the author is invisible to them -- F142's measured case
            # arriving through its own fallback. An evidence row is the one record of authorship
            # that reviewing does not manufacture (`agents_that_recorded_evidence_for`), and it is
            # the record `_guard_reviewer_is_not_the_author` already refuses this entry on and
            # `_guard_author_is_not_reviewer` already refuses the verdict on -- so an assignee named
            # by it can neither be entered here legitimately nor finish the review, and reporting it
            # as a reviewer holding the task strands the task. Where neither record names the
            # assignee nothing distinguishes an author from a reviewer the operator assigned, and
            # the ladder would refuse anyway for want of evidence naming a commit: F154's sentence
            # below is that row's answer.
            if task.assignee:
                # **Another agent's review turn on the task, where the holder has none** (D3 of
                # `a-flow-stages-its-review-in-the-dispatch`). The dispatch stages a review, so a
                # restaff leaves the silent reviewer named until its replacement's turn is
                # dispatched, and the F70 recovery leaves the author named until its reviewer's is.
                # That turn is the task's attendance: in flight, named for the agent it is for --
                # not a wedge, not recovered again -- or, where its delivery was refused, surfaced
                # with the refusal's words instead of the holder's silence.
                if not attendance.attends(task.id, task.assignee):
                    waiting = _waiting_review_turn(attendance, task, excluding=task.assignee)
                    if waiting is not None:
                        agent, sentence = waiting
                        if sentence is None:
                            in_flight.append((task.id, agent))
                        else:
                            unstaffed.append((task.id, sentence))
                        continue
                # F505: an evidence author holding the review cannot finish it either. One
                # predicate with the dispatch's holder check, which must let the reviewer this
                # recovery staffs replace that author (D5).
                wedged_review = await assignee_produced_the_work(
                    session,
                    task,
                    completion=await facts.completion(task),
                    authors=await facts.evidence_authors(task),
                )
                # **Never while a turn is on the task.** A wedge is a row nobody is working; one with
                # a turn running or queued on it is attended, whoever holds it, and restaffing it
                # would put a second review beside a live one. The evidence term above makes that
                # reachable -- an author's turn recording as it finishes, or a staffed reviewer
                # recording evidence mid-review -- so the recovery waits for the turn to end, and
                # the next firing decides.
                # `wedge_deferred` (R3): the surfacing below asks the pair question, and a wedge
                # this guard defers must not then be surfaced as the author being a reviewer.
                wedge_deferred = False
                if wedged_review and attendance.attended(task.id):
                    wedged_review = False
                    wedge_deferred = True
                if not wedged_review:
                    in_flight.append((task.id, task.assignee))
                    if not wedge_deferred and not attendance.attends(task.id, task.assignee):
                        # **Both collections, deliberately** (finding F154). The row stays in
                        # `in_flight` because `_cannot_staff` is where `task_attribution` reads the
                        # board's `held` capacity from, and F63 split that word out of `working` to
                        # mean precisely this task -- removing the row here would revert that two
                        # modules away, in a field this function never reads. It joins `unstaffed`
                        # as well because that is what carries a sentence: the F64 rule below
                        # promotes `unstaffed[0][1]` to `stall_reason`, and `_do_fire_job` emits
                        # one `review_unstaffed` per entry.
                        #
                        # What must not come back is the sentence `_loop_candidates`' own docstring
                        # records as the pre-F45 defect -- "no claimable task among 1 open
                        # (1 under_review)", a fact about the queue standing in for a fact about
                        # one task. The F64 promotion replaces it before the decision is built.
                        surfaced_rows.add(task.id)
                        refusal = attendance.refusal(task.id, task.assignee)
                        # A refused delivery first, then approval held for the operator, then the
                        # generic wedge: "ask them again" would meet the same refusal.
                        if refusal is not None:
                            reason = _refused_review_reason(
                                task,
                                task.assignee,
                                refusal,
                                attendance.refused_here(task.id, task.assignee),
                            )
                        else:
                            from .requirement_gate import approval_held_for_operator

                            hold = await approval_held_for_operator(
                                session, task, candidate=task.assignee
                            )
                            reason = (
                                _wedged_review_reason(task, task.assignee)
                                if hold is None
                                else _approval_held_reason(task, task.assignee, hold)
                            )
                        unstaffed.append((task.id, reason))
            if not wedged_review:
                continue

        if not wedged_review and task.status not in REVIEWABLE_LOOP_TASK_STATUSES:
            # Ordinary work, resolved per design D12.
            #
            # **Before anybody is resolved for it**, because a task another agent's turn already
            # holds cannot be staffed onto *anyone*: `trigger_agent_directly` refuses a second
            # writing turn on one task's checkout outright (design D8). Asked here rather than
            # below the resolution so the firing does not spend its default agent on a selection
            # it is about to drop -- `default_taken` is set by the branch below and would leave
            # the job's own agent idle for the rest of the walk.
            #
            # Two ways to arrive here, and the per-agent view sees neither: two flows racing on
            # one task, and a task left `in_progress` with its `assignee` cleared or never set,
            # where the `agent in running` branch below finds nobody to recognise as busy.
            #
            # **Recorded rather than skipped, for finding F23's reason** -- the same reason the
            # `agent in running` branch below records rather than skipping. A bare `continue` drops
            # the row from the walk, and the board reads this same walk to ask what the loop is
            # working on, so a flow whose work is being done reports itself stalled with
            # `current_tasks: []`. The pair is `(task, the agent that holds it)`: the turn actually
            # running, not the one this firing wanted to start.
            holder = held.get(task.id)
            if holder is not None:
                in_flight.append((task.id, holder))
                continue
            # The default builder this task's review needs: nobody reviews their own work, so it
            # builds nothing here and the paths below find somebody else (F1092, F767, F864).
            judging_default = (
                build_default
                if build_default
                and not task.assignee
                and await _default_builder_must_check(
                    task, build, build_default, withheld_judges, facts
                )
                else None
            )
            if task.assignee:
                # Already staffed; this firing is *resuming* it, not staffing it. Overwriting the
                # assignee with the job's default here is the defect group 5's spec review found:
                # under width it hands one agent's running task to another and briefs them for it.
                agent = task.assignee
                # An archived assignee cannot be triggered (`agent_trigger` refuses the turn), so
                # selecting the task for them only produces a refused turn and a loop that says
                # nothing (design D7). Adoption keeps the assignee, so this is reachable. Neither
                # the task nor the agent is changed: resetting either is a transition nobody made.
                if agent in archived_agents:
                    unstaffed.append(
                        (
                            task.id,
                            f"{task.display_id} is held by {agent}, who is archived; unarchive {agent} "
                            f"or reassign the task",
                        )
                    )
                    continue
                # An assignee with its briefing already queued for it, whatever holds that turn
                # (a hold, a spent budget, an unavailable conversation), is attended: another
                # briefing would be one more copy (F370, F368). One with nothing queued for this
                # task falls through and is briefed once, and that briefing names the task, so the
                # next firing finds it here.
                # A preferred builder (F1112): work nobody has started goes to a free agent rather
                # than waiting for a busy one, where the document said the name is a preference.
                if (
                    (agent in running or await facts.held_for(loop.project_id, agent, task))
                    and task.status in ("pending", "assigned")
                    and not attendance.attended(task.id)
                    and agent == task.builder
                    and _builder_is_a_preference(task, build)
                ):
                    stand_in = next(
                        (n for n in free if n not in taken and n not in read_only and n != agent),
                        None,
                    )
                    if stand_in is not None:
                        agent = stand_in
                if agent in running or attendance.attends(task.id, agent):
                    # That agent's turn is still going, so this firing cannot start it -- the old
                    # whole-firing busy guard, scoped to the one selection it is actually about.
                    #
                    # **Recorded rather than skipped** (finding F23). A bare `continue` here removed
                    # the task from the walk entirely, so the board -- which reads this same
                    # function to ask what the loop is *working on* -- saw no current item and then
                    # reported a stall, for a flow whose agents were all mid-turn.
                    in_flight.append((task.id, agent))
                    continue
                refusal = attendance.refusal(task.id, agent)
                if refusal is not None:
                    # Input for this agent whose delivery was refused is not a turn on the task,
                    # and briefing again would only queue a copy behind it (operator, 2026-09-24).
                    # Recorded in flight (F63) and surfaced with the refusal's words; the operator
                    # fixes what it names and withdraws the input.
                    in_flight.append((task.id, agent))
                    surfaced_rows.add(task.id)
                    unstaffed.append(
                        (
                            task.id,
                            _refused_work_reason(
                                task, agent, refusal, attendance.refused_here(task.id, agent)
                            ),
                        )
                    )
                    continue
                abandonment = attendance.abandonment(task.id, agent)
                if abandonment is not None:
                    # The Hub gave up delivering this task to `agent` after repeated failed runs
                    # (F819). Briefing again would spend three more failures on the same agent, and
                    # the loop reading "Active" hid it. Surfaced with the run's own words until
                    # something newer happens on the pair.
                    in_flight.append((task.id, agent))
                    surfaced_rows.add(task.id)
                    unstaffed.append((task.id, _abandoned_work_reason(task, agent, abandonment)))
                    continue
                if agent in taken and not parallel:
                    deferred.append(
                        (
                            task.id,
                            f"{agent} already holds another selection in this firing and may take "
                            f"only one at a time",
                        )
                    )
                    continue
            elif (
                build is not None
                and not task.build_id
                and _free_of_the_build(free, taken, read_only, build_workers)
            ):
                # A task in the build's flow that is not the build's: a fix task the Hub filed. It
                # goes to a free agent the build does not need, and to the paths below only where
                # there is none: it must not delay the build's own tasks (F1112).
                agent = _free_of_the_build(free, taken, read_only, build_workers)
            elif (task.build_id and task.builder) or (build_default and not judging_default):
                # **A build's task goes to its own builder, and to nobody else**
                # (`flow-gives-task-to-its-builder`). Before the default and the pool, which are
                # for work nobody was named for: the builder need not be among the build's
                # builders, and is not withheld for being named to check other work (F767). Reached
                # where the build gave the task to nobody -- its builder was not an open agent then
                # -- or its holder was cleared since. A builder who is not an open agent holds the
                # task, saying so, rather than letting the pool substitute somebody. A task naming
                # nobody is the build's default builder's on the same terms (F1092).
                agent = (task.builder if task.build_id else None) or build_default
                record = next(
                    (r for r in await facts.roster(loop.project_id) if r.name == agent), None
                )
                if record is None or not record.has_runner:
                    from .builds import not_open_reason

                    reason = (
                        not_open_reason(task, "builder", agent)
                        if record is None
                        else f"{task.display_id}'s builder {agent} has no runner bound, so its work is "
                        f"held and given to nobody else. Bind a runner to {agent}."
                    )
                    unstaffed.append((task.id, reason))
                    continue
                if (
                    agent in running
                    or await facts.held_for(loop.project_id, agent, task)
                    or attendance.attends(task.id, agent)
                ):
                    # Busy: the task waits for its builder (in flight, F23), and nobody else is
                    # given it in the meantime.
                    in_flight.append((task.id, agent))
                    continue
                if await facts.is_read_only(loop.project_id, agent):
                    unstaffed.append(
                        (
                            task.id,
                            f"{task.display_id}'s builder {agent} is read-only and holds no task's work, "
                            f"so its work is held and given to nobody else.",
                        )
                    )
                    continue
                if agent in taken and not parallel:
                    deferred.append(
                        (
                            task.id,
                            f"{agent} already holds another selection in this firing and may take "
                            f"only one at a time",
                        )
                    )
                    continue
            elif (
                not default_taken
                and not default_withheld
                and default_agent not in read_only
                and default_agent not in running
                and default_agent not in taken
                and default_agent != judging_default
                and not await facts.held_for(loop.project_id, default_agent, task)
            ):
                # D2's default, still first in line for the first unstaffed task.
                #
                # Tested against `running`, deliberately **not** against `free`. `free` is the
                # recruitment pool — it additionally demands a roster row with a bound runner and
                # no active work, which is right for an agent the flow is choosing and wrong for
                # the one the operator already chose when they created the job. Requiring it here
                # made a loop whose agent holds any active task, or whose project has no roster
                # rows at all, resolve nobody and read as stalled — caught by
                # `test_the_board_summary_agrees_with_the_firing_for_a_gated_queue`, since the
                # board derives its current item from this same walk.
                agent = default_agent
                default_taken = True
            else:
                candidate = next(
                    (
                        name
                        for name in free
                        if name not in taken and name not in read_only and name != judging_default
                    ),
                    None,
                )
                if candidate is None and parallel:
                    # Everybody free already has a selection; with the switch on one of them
                    # takes another (FR-4), the first in the pool's order.
                    candidate = next(
                        (n for n in free if n not in read_only and n != judging_default), None
                    )
                if candidate is None:
                    # Width is bounded by available agents (design D5) and this is that bound
                    # being reached, not a fault. **For a documentless loop `free` is always empty**
                    # (`_agents_a_loop_may_staff`, design D1, D2), so the bound here is now one
                    # agent, permanently — the job's own, already spent by the branch above — and
                    # not merely "however many happen to be idle right now". A reader who does not
                    # know that will read this `continue` as a bug for a loop and a non-event for a
                    # flow, where the pool is still the project's. Nothing is recorded: the task
                    # keeps its status and its assignee, and the next firing considers it again.
                    continue
                agent = candidate
            selections.append(LoopSelection(task=task, agent=agent))
            taken.add(agent)
            continue

        # **A loop that declares no document does not staff a review at all** (design D5,
        # finding F161). Not a trim of behaviour the corpus never covered -- `agent-flows:13` says
        # a loop declaring no document "SHALL be unaffected by [that capability's requirements] and
        # SHALL behave exactly as it does today", and that capability's own Purpose enumerates
        # "reviewer resolution, review dispatch and its handover briefings" among what it owns. The
        # arm below applies all three to a documentless loop, so this restores the corpus rather
        # than trimming behaviour the corpus never covered.
        #
        # And it is unstaffable in practice as well as forbidden in principle: a loop has one agent
        # and no second party, so every reviewer this arm could resolve is the author, whom
        # `_guard_reviewer_is_not_the_author` refuses on arrival. What the operator saw (F161) was
        # a firing reporting a missing commit to review, on every firing, for finished work.
        #
        # **The fresh-review branch only.** A `wedged_review` row is an `under_review` task carried
        # here by the F70 recovery so a real reviewer replaces the author wedged in `assignee`.
        # That is `task-lifecycle-governance:317`'s reassignment, not a new review, and the
        # recovery path deliberately records no `in_flight` entry (`:1349`) -- so excluding it here
        # would drop the row out of the walk recording nothing at all, which is F23's silence
        # arriving through a third door, in a change whose purpose is to end a stall nobody sees.
        #
        # The operator's own dispatch is untouched: this removes a loop's *selection*, never the
        # by-hand review that `task-lifecycle-governance:1481` requires to stay staffable.
        # **A review turn already waiting on the task takes it out of the pool** (D2 of
        # `a-flow-stages-its-review-in-the-dispatch`). The dispatch, not the firing, stages a
        # review now, so a review the flow queued and the reviewer has not yet started leaves the
        # task `completed`, and only its waiting entry says somebody has it. Running or queued: in
        # flight, the pool exclusion that keeps the ladder from staffing it twice (F45). Refused:
        # surfaced with the refusal, and no reviewer staffed -- another would queue behind it.
        # Before the documentless branch, deliberately: an operator's review queued for a busy
        # reviewer on a loop's task is in flight there too, not awaiting landing.
        if not wedged_review:
            waiting = _waiting_review_turn(attendance, task)
            if waiting is not None:
                agent, sentence = waiting
                if sentence is None:
                    in_flight.append((task.id, agent))
                else:
                    unstaffed.append((task.id, sentence))
                continue

        if not wedged_review and not loop.spec_document_id:
            awaiting_landing.append(task.id)
            continue

        # Finished work. **The ladder decides, always** — not "the job's agent if it happens to be
        # eligible". A declared reviewer that resolves outranks the job's own agent, or the
        # declaration would be advisory; and D4 is the one statement of who reviews.
        # **Three arms, and none of them is silent** (F142). `agent_that_completed` returning
        # `None` is two different facts about a task and the walk used to drop both with a bare
        # `continue` that recorded nothing -- not `unstaffed`, not `deferred`, not `in_flight`, not
        # `gated`, no log, no event. Measured live on 2026-08-30: a flow whose only task the
        # operator had marked finished reported *"no claimable task among 1 open (1 completed)"* on
        # every firing, forever, while the actual cause was a property of that one task and had a
        # remedy. `completed` has no exit that returns the work to an agent, so the operator could
        # not resolve it either.
        attribution = await facts.completion(task)
        if not attribution.recorded:
            # **Nothing completed it.** The row was written straight into the status or predates
            # the transition table. No record rules any agent out, so nothing rules out the author
            # either, and the task stays claimable by nobody -- `task_is_claimable_by`'s asymmetry,
            # unchanged. What changes is that the operator is *told*, by name, because nothing a
            # flow can do will give this task provenance it never had and a later firing will not
            # pick it up.
            unstaffed.append(
                (
                    task.id,
                    "this task is finished but has no recorded completion, so the flow cannot rule "
                    "any agent out as its author and will not offer it to one. Reviewing it "
                    "directly is the way forward.",
                )
            )
            continue
        # **Not while the turn that finished it is still running** (task-1d2e8ad5d79a). An author
        # marks its task `completed` mid-turn, and its work is committed to the task branch only
        # when that turn ends. Measured on slice 2 of the red thread: completed 22:59:57, the flow
        # fired 23:00:00, the author's snapshot landed 23:00:08 -- and the reviewer was handed the
        # branch's base commit, master's previous integrate, and reviewed nothing. Deferred, so the
        # next firing offers it once the work is on the branch.
        #
        # **In flight, not deferred** (F1049, `the-mender-wakes-only-for-real-stalls`). The turn
        # really is on the task -- `task_attribution` reads it as `working` -- so the task is being
        # attended, and a firing that finds nothing else claimable must not call that a stall.
        # `deferred` is "not an event, and not a stall", but the stall path never consulted it:
        # on :8000's night of 2026-10-26/27 six `loop_stalled` stalls, each woken to an Opus mender,
        # were this three-second gap (the flow fires 3 s after `completed`, while the turn runs).
        # The end of that turn requests the firing that offers the review (`flow_advance.after_run`);
        # a turn that never ends is the stall sweep's (`dead_run`, `no_progress`), which does not
        # read this decision.
        still_running = await facts.agent_running_on(loop.project_id, task.id)
        if still_running is not None and not wedged_review:
            in_flight.append((task.id, still_running))
            continue

        # **Can a review turn be provisioned for this at all?** Asked before a reviewer is
        # resolved, because a task with no commit to check out cannot be reviewed by anybody, and
        # `prepare_review_turn` is going to refuse it either way.
        #
        # Asked with the function the trigger itself uses, not a reimplementation of the rule, so
        # the gate and the refusal cannot come to different answers. Measured live: a loop claimed
        # a task, the agent completed it *without recording evidence*, and the next firing selected
        # it for review. `enter_selected_task` moved it `completed -> under_review` and named a
        # reviewer, and only then did the trigger refuse — leaving the task wedged with a reviewer
        # who never ran, and the firing recorded `failed`. Every firing after that repeated it.
        #
        # `unstaffed`, so the walk continues and the operator is told (D4's "surface the step, not
        # stop the flow", and F64's "say why, not merely that"). The remedy is the author's, and
        # the sentence has to name it: nothing here can conjure a commit.
        from . import task_integration

        review_target = await task_integration.review_target(session, task)
        if not review_target.resolved:
            refusal = review_target.refusal or "there is no commit to review"
            # The evidence remedy only where evidence decides: a task with no requirement has no
            # branch to review, and recording evidence is not what it is missing.
            if review_target.evidence_would_resolve:
                refusal += (
                    " Until the work that finished this task is recorded as evidence naming a "
                    "commit, no reviewer can be given anything to look at."
                )
            unstaffed.append((task.id, refusal))
            continue

        # **Not while the task's check run is undecided** (`checks-run-before-anyone-reviews`, D6).
        # On :8000's night of 2026-10-26/27 three reviews ran beside a failing suite and found what
        # the checks found (about 52 min of Opus). Deferred, naming the run and how long it has run,
        # and the walk goes on; a run is requested by the firing where none is current, a pass asks
        # for this firing again (`project_checks._after_decided`), and a failure of the task's own
        # returns it to its builder instead of to a reviewer. A wedged review is already
        # `under_review`: its reviewer is replaced as before, and briefed with the checks as today.
        #
        # **Not a stall**, the same way the author's turn above is in flight and not one (F1049,
        # slice N): the checks are the Hub attending the task, and a wait of the suite's 8-16 min
        # must not wake the mender. Kept in `deferred` -- what it says is "not yet, and why" -- and
        # in `checks_waits`, which the end of the walk reads instead of the stall path.
        if not wedged_review:
            from . import project_checks

            wait = await project_checks.review_wait(session, task)
            if wait is not None:
                deferred.append((task.id, wait.reason))
                checks_waits.append((task.id, wait))
                continue

        # **A flow-driven Fast build stages no review** (`fast-approves-without-a-reviewer`, D4):
        # its checks have passed (or it has none), so the flow approves it as the operator's job.
        # Approval still runs the checks and every gate (slice L applies unchanged).
        if not wedged_review and task.build_id and task.level == "fast":
            approvals.append(task.id)
            continue

        # **Who may not be given the review** (`a-two-profile-build-cannot-deadlock-and-a-stall-
        # says-so`, D2): every thread of the builder profile, and an author by name only where a
        # fact of its carries no lineage -- the review opens a new conversation, which no
        # authoring thread is, so another thread of the checker profile takes it rather than the
        # flow stalling (FR-3). Where the operator completed it, every agent any record associates
        # with the task, as before (F142): with no completion row the author is not provable from
        # anything, and over-inclusive is the safe direction.
        exclude = await review_exclusions(session, task)

        choice = await resolve_reviewer(
            session,
            task,
            project_id=loop.project_id,
            exclude=exclude,
            unavailable=taken,
            facts=facts,
        )
        if choice.agent is not None and choice.rung == "declared":
            # A named checker with no runner cannot be given the review, and no new thread
            # changes that: held and surfaced naming the cause (D4), never substituted.
            record = next(
                (r for r in await facts.roster(loop.project_id) if r.name == choice.agent), None
            )
            if record is not None and not record.has_runner:
                unstaffed.append(
                    (
                        task.id,
                        f"{task.display_id}'s checker {choice.agent} has no runner bound, so its "
                        f"check is held and given to nobody else. Bind a runner to "
                        f"{choice.agent}, or name a different checker.",
                    )
                )
                continue
        if choice.agent is not None:
            selections.append(LoopSelection(task=task, agent=choice.agent, is_review=True))
            taken.add(choice.agent)
            continue
        if choice.rung == "deferred":
            # D6 again, reached through the ladder rather than through resumption. Not `unstaffed`:
            # the declaration is fine and the operator has nothing to fix.
            deferred.append((task.id, choice.reason or "already taken by this firing"))
            continue
        # Rung 1b or rung 3. Surfaced, and the walk **continues**: D4 says surface the step, not
        # stop the flow, and a queue holding an unstaffable review behind ordinary work should do
        # the ordinary work rather than sit still. The operator learns about the review either way.
        unstaffed.append((task.id, choice.reason or "could not staff this step"))

    if selections:
        return FiringDecision(
            kind=DECISION_CLAIM,
            selections=tuple(selections),
            _cannot_staff=tuple(in_flight),
            unstaffed=tuple(unstaffed),
            deferred=tuple(deferred),
            checks_waits=tuple(checks_waits),
            approvals=tuple(approvals),
        )

    if (
        checks_waits
        or approvals
        or (in_flight and any(task_id not in surfaced_rows for task_id, _ in in_flight))
    ):
        # **Checked before the stall, and that order is the fix** (finding F23). A queue whose work
        # is being done is not waiting on anything; asking `_stall_reason_from_walk` here would
        # count those very tasks as "open" and report the flow stalled at its busiest.
        #
        # **And `in_flight` alone is not that queue** (finding F154). This branch's own constant
        # says "every candidate is already being worked by an agent mid-turn", which was being
        # claimed on the strength of an assignee. At least one row must be work somebody is
        # actually doing for that sentence to be true. Where every row is a wedged review, the
        # firing falls through to the stall path, where the `unstaffed` entries recorded on the
        # walk name the task and the agent.
        #
        # Asked of `surfaced_rows` rather than of the predicate again, and that distinction has
        # teeth: the ordinary-work arm records in flight from `agent in running` as well as from
        # `held`, so a run bound to no task at all is still work being done. A decision that
        # re-asked a per-task question here would report three agents mid-turn as a stall.
        #
        # **A review waiting for its task's check run is the same case** (`checks-run-before-
        # anyone-reviews`, D6): the Hub is checking that work right now, and its end asks for this
        # firing. Not `in_flight` -- no agent holds it, and `task_attribution` must not say one
        # does -- but the firing has nothing to start and nothing wrong to report.
        return FiringDecision(
            kind=DECISION_IN_FLIGHT,
            _cannot_staff=tuple(in_flight),
            unstaffed=tuple(unstaffed),
            deferred=tuple(deferred),
            checks_waits=tuple(checks_waits),
            approvals=tuple(approvals),
        )

    stall_reason = await _stall_reason_from_walk(session, loop, gated, facts)
    if stall_reason is None and await facts.approved_tasks_landing(loop, LANDING_IN_FLIGHT):
        # **A landing in progress is work in progress** (design D2, F1080). The queue's only open
        # work is approved tasks the landing queue is checking or merging, or a pull request not
        # merged yet; its end decides whether a task comes back. Neither a stall nor an empty queue
        # to fill -- the same rule F1049 gave a review about to start. A `held` landing waits on
        # the operator and is not this case.
        return FiringDecision(
            kind=DECISION_IN_FLIGHT, unstaffed=tuple(unstaffed), deferred=tuple(deferred)
        )
    if stall_reason is None:
        # **A held landing is a stall, not an empty queue** (operator, 2026-11-03). It keeps the
        # queue from draining (`_loop_stop_reason`), and it is not in flight (above), so without
        # this it fell to `DECISION_PROCEED_EMPTY` -- the never-filled case -- and the flow fired
        # its agent every tick with nothing to do: 100 empty DeveloperOpus turns in a day while
        # four approved tasks' landings waited on the operator.
        held = await facts.approved_tasks_landing(loop, (landing_queue.HELD,))
        if held:
            stall_reason = _held_landing_stall_reason(held)
    if stall_reason is None:
        # **Approved work that did not land is not done either** (`work-is-done-when-it-has-
        # landed-on-master-not-when-it-is-approved`, FR-5): the queue does not drain while it
        # waits, and no agent turn of the flow's moves it, so it is a stall like a held landing.
        unlanded = await facts.approved_tasks_landing(
            loop, (landing_queue.NOT_LANDED, landing_queue.SENT_BACK)
        )
        if unlanded:
            stall_reason = _not_landed_stall_reason(unlanded)
    if stall_reason is None:
        return FiringDecision(
            kind=DECISION_PROCEED_EMPTY, unstaffed=tuple(unstaffed), deferred=tuple(deferred)
        )
    if unstaffed:
        # **Finding F64: say why, not merely that.** Reaching here means no selection and nothing
        # in flight, so nothing was claimable — and `_stall_reason_from_walk` describes that as a
        # property of the *queue* ("no claimable task among 2 open (2 completed)"). When `unstaffed`
        # is non-empty that attribution is wrong in the way that matters: the queue is holding work
        # which is ready this second, and what is missing is an agent permitted to take it. The two
        # remedies are opposite — add tasks, or add an agent — and the operator acts on whichever
        # the card names.
        #
        # The rung-3 sentence was already being computed on this very walk and emitted as a
        # `review_unstaffed` event; it simply never reached the surface an operator looks at. This
        # is not F23 returning: that fix put the `in_flight` branch *above* the stall check so a
        # busy flow stops calling itself stalled, and it works. This is the neighbouring case, a
        # flow that is neither busy nor short of work but short of eligible agents, which had no
        # branch of its own.
        #
        # The first reason, not a join of all of them: when a queue holds several unstaffable
        # reviews they are unstaffable for the same reason, and a card is a line rather than a
        # report. The event stream still carries one entry per task.
        stall_reason = unstaffed[0][1]
    elif awaiting_landing:
        # **Quiet is not the same as absent** (design D5). With the review arm gone, a loop whose
        # only open task is `completed` walks to the end and falls to the generic sentence -- the
        # one the arm above records as measured live on 2026-08-30 and wrong for precisely this
        # shape: it describes a property of the queue where the cause is a property of one task,
        # and it names no remedy. Here the cause is fully known and the remedy is the operator's,
        # so the firing says so.
        #
        # It outranks the gated sentence `_stall_reason_from_walk` may have produced, because a
        # prerequisite awaiting approval is cleared by exactly this action; and it yields to
        # `unstaffed`, which by F64's rule names a step the flow tried to take and could not.
        stall_reason = _landing_stall_reason(len(awaiting_landing))
    return FiringDecision(
        kind=DECISION_STALLED,
        stall_reason=stall_reason,
        # **Carried on this branch too, and it was not before** (finding F154). Until a stall could
        # coexist with a cannot-staff row this was empty here by construction, so omitting it cost
        # nothing. It costs the board now: `task_attribution` reads this collection to choose
        # between `held` and `assigned`, and a wedged review that reached the stall path without it
        # would report its reviewer as merely assigned -- undoing F63 by moving the row rather than
        # by editing anything F63 touched.
        _cannot_staff=tuple(in_flight),
        unstaffed=tuple(unstaffed),
        deferred=tuple(deferred),
    )


async def _approve_at_fast(
    session: AsyncSession, job: AIJob, loop: Loop, task_ids: "Sequence[str]"
) -> None:
    """Approve each of *task_ids* as *job* (origin `job`, the operator's authority), each in its own
    savepoint and committed: a refusal -- the checks moved, a conflict -- leaves that task
    completed for the next firing and is logged, never raised. A task approved here hands work on,
    so the flow is asked to fire again once this commits (its own moves never ask for themselves).
    """
    from .task_transition_service import TransitionRefusedError
    from .task_transitions import operator as operator_actor

    approved = 0
    for task_id in task_ids:
        task = await session.get(Task, task_id)
        if task is None or task.status != "completed":
            continue
        try:
            async with session.begin_nested():
                await apply_transition(
                    session, task, "approved", operator_actor(), origin=ORIGIN_JOB, job_id=job.id
                )
            approved += 1
        except TransitionRefusedError as refusal:
            logger.info("Job %s did not approve %s at Fast: %s", job.id, task_id, refusal)
    await session.commit()
    if approved:
        from . import flow_advance

        flow_advance.request(loop.id)


async def _loop_stall_reason(session: AsyncSession, loop: Loop, *, agent: str) -> Optional[str]:
    """Why a firing that claimed nothing should be skipped rather than spawned, or `None`.

    A loop's queue has three states, and until 2026-08-20 the firing distinguished none of them:

        nothing ready YET   open work, none claimable   -> skip this firing, keep polling
        nothing LEFT        every task terminal         -> `_loop_stop_reason`, stop for good
        never filled        no tasks at all             -> fire; the agent's job is to fill it

    Only the middle case had an answer. The first presented identically to the third, so a loop
    whose tasks had all reached `completed` with nothing reviewing them spawned an agent on every
    cron tick forever, claimed nothing, and never stopped -- a status in neither
    `CLAIMABLE_LOOP_TASK_STATUSES` nor `TERMINAL_FOR_BINDING` is invisible to the claim and counted
    as open by the stop condition at the same time. Reproduced before it was fixed, in
    `test_loop_whose_tasks_are_all_completed_but_unapproved_spins`.

    `completed`, `under_review` and `blocked` are what remain in that gap, and all three belong
    there: each means "someone else's turn". An earlier version of this docstring called the first
    two "the only two", which was wrong -- `revision_needed` was a third, and it did *not* belong, so
    it became claimable on 2026-08-20 rather than stalling here. `blocked` joined the gap from the
    other direction on 2026-08-21, leaving the claim rather than entering it: its "someone else" is a
    person holding an unanswered question, which is the most literal membership of the three.
    `test_a_stalled_loop_queue_is_neither_claimable_nor_drained`
    derives the gap from the transition map instead of restating it, so the next status added to the
    machine cannot fall into it unnoticed.

    A **fourth** case joined on 2026-08-21 (`task-dependencies` design D10, section 9): every
    claimable-status candidate exists but `dependency_gate` refuses all of them. Reported
    separately from the generic "no claimable task among N open" message, and split further into
    "still awaiting approval" versus "gated on a rejected prerequisite" -- the two remedies differ
    (wait/review, or reopen the document), the same distinction `dependency_gate.DependencyRefusal`
    itself keeps between `unmet` and `rejected`. A rejected-gated queue stalls rather than stops for
    the same reason as the `completed`/`under_review` case: `rejected -> pending` is operator-only
    and reversible, and stopping the loop (`job.enabled = False`, `remove_job`) would not come back
    on its own once reversed.

    Skipping rather than stopping is deliberate: stalled is not finished. `_loop_stop_reason`'s
    branch sets `job.enabled = False` and calls `remove_job`, which for a queue waiting on a review
    that has simply not happened yet would kill the loop permanently -- and approving the task
    afterwards would not bring it back. A skipped firing costs nothing and recovers by itself on the
    next tick.

    Returns `None` for a queue that has never been filled or is fully drained, so neither the
    create-then-populate order nor `_loop_stop_reason`'s own territory is disturbed.
    """
    _, gated = await _first_startable_candidate(session, loop, agent=agent)
    return await _stall_reason_from_walk(session, loop, gated)


def own_review_remedy(task: Task) -> str:
    """What a refused actor can do about *this* task's own review, by status (design D1).

    Public, without a leading underscore, because `agent_trigger` imports it at module level for
    `review_dispatch_refusal` -- the same rule `enter_selected_task`'s docstring states for the
    same situation. `scheduler` imports nothing from `agent_trigger`, so there is no cycle.

    Only the status-only sentence: whether anyone else is free to take the review has no bearing on
    a refusal aimed at one named reviewer, so that clause (rung 3's own, once re-derived) is not
    this helper's to append.

    **`completed`: names Land it, and promises nothing.** `land_task` evaluates the approval gate
    before it moves anything, and `_check_unaccepted` refuses when evidence naming a commit is
    still waiting to be judged and nothing else would merge -- which a flow's own arm guarantees is
    the shape of the evidence here. Land it *reviews* the work; it does not promise to *approve* it.

    **`under_review`: names the three exits, never Land it.** `land_task` refuses an `under_review`
    task with a 409, so naming Land it there would name an action that refuses.

    Asserts the task's status is one of these two -- a caller reaching this for any other status is
    the sibling directory's own gap to close, once its rung-3 clause logic is re-derived against
    `F352-free`, not this helper's to silently paper over.
    """
    assert task.status in ("completed", "under_review"), (
        f"own_review_remedy called on task {task.id!r} with status {task.status!r}, "
        "neither 'completed' nor 'under_review'"
    )
    if task.status == "completed":
        return "Land it, on the task, to review it yourself."
    return "Decide it yourself: approve, reject, or send it back with revision_needed."


def _fit_sentence(build, title: str, refusal: str) -> str:
    """Shortens the quoted title, then the refusal, so the remedy is never the part cut.

    The sentence reaches `JobRun.error_summary` through the stall write; `!r`'s escapes can grow a
    long title well past what the model-level fit would leave room for.
    """
    text = build(title, refusal)
    while len(text) > JOB_RUN_ERROR_SUMMARY_CHARS and title:
        title = title[:-1]
        text = build(title + "…", refusal)
    while len(text) > JOB_RUN_ERROR_SUMMARY_CHARS and refusal:
        refusal = refusal[:-1]
        text = build(title + "…", refusal + "…")
    return text


def _refused_review_reason(task: Task, reviewer: str, refusal: str, refused_here: bool) -> str:
    """A review whose delivery to the named reviewer was refused (design D4)."""

    def _sentence(title: str, words: str) -> str:
        if refused_here:
            return (
                f"{reviewer} is named on {task.display_id} ({title!r}) as its reviewer, and delivering "
                f"the review to them was refused: {words} Fix what it names, review it yourself, "
                f"or send it back with revision_needed."
            )
        return (
            f"{reviewer} is named on {task.display_id} ({title!r}) as its reviewer, and the review is "
            f"queued behind refused input: {words} Fix what it names or withdraw that "
            f"input, review it yourself, or send it back with revision_needed."
        )

    return _fit_sentence(_sentence, task.title, refusal)


def _refused_staffing_reason(task: Task, agent: str, refusal: str, refused_here: bool) -> str:
    """A review turn queued for *agent* whose delivery was refused (D2 of
    `a-flow-stages-its-review-in-the-dispatch`). No reviewer is staffed in its place: a second
    review turn would queue behind the refused one and usually meet the same refusal."""

    def _sentence(title: str, words: str) -> str:
        middle = (
            "was queued and delivering it was refused"
            if refused_here
            else f"was queued behind input for {agent} whose delivery was refused"
        )
        return (
            f"{agent}'s review of {task.display_id} ({title!r}) {middle}: {words} Fix what it names, "
            f"withdraw that input so the flow can staff the review again, or land it yourself."
        )

    return _fit_sentence(_sentence, task.title, refusal)


def _waiting_review_turn(
    attendance: "TaskAttendance", task: Task, *, excluding: Optional[str] = None
) -> "Optional[tuple[str, Optional[str]]]":
    """`(agent, None)` for a review turn that will reach the task, `(agent, sentence)` for one whose
    delivery was refused, or `None` -- read once for D2 and D3 so the two cannot disagree."""
    turns = attendance.review_turns(task.id, excluding=excluding)
    if not turns:
        return None
    agent, how = turns[0]
    if how.how != ATTENDING_REFUSED:
        return agent, None
    return agent, _refused_staffing_reason(task, agent, how.refusal or "", how.refused_here)


def _abandoned_work_reason(task: Task, agent: str, words: str) -> str:
    """Ordinary work whose delivery the Hub stopped retrying; no firing will brief it again (F819)."""

    def _sentence(title: str, words: str) -> str:
        return (
            f"{agent} could not start: {words} The Hub stopped retrying, and {task.display_id} ({title!r}) "
            f"is still assigned to {agent}. Fix {agent}'s runner and message {agent}, or reassign "
            f"the task."
        )

    return _fit_sentence(_sentence, task.title, words)


def _refused_work_reason(task: Task, agent: str, refusal: str, refused_here: bool) -> str:
    """Ordinary work whose turn was refused delivery; no firing will retry it (design D4)."""

    def _sentence(title: str, words: str) -> str:
        middle = (
            "and delivering its turn to them was refused"
            if refused_here
            else "and its briefing waits behind refused input"
        )
        return (
            f"{agent} holds {task.display_id} ({title!r}), {middle}: {words} No firing will retry it. "
            f"Fix it, then withdraw that input so the next firing briefs {agent} again, or reject "
            f"the task."
        )

    return _fit_sentence(_sentence, task.title, refusal)


def _approval_held_reason(task: Task, reviewer: str, hold: "ApprovalHold") -> str:
    """A review nobody is doing because the gate's refusal is the operator's to lift (D3).

    Remedy first, and never the part cut: the fit trims the title, not the remedy.
    """

    def _sentence(title: str) -> str:
        return (
            f"Approval of {task.display_id} ({title!r}) waits on you: {hold.remedy}. {reviewer} is named "
            f"as its reviewer and cannot approve it until then."
        )

    title = task.title
    text = _sentence(title)
    while len(text) > JOB_RUN_ERROR_SUMMARY_CHARS and title:
        title = title[:-1]
        text = _sentence(title + "…")
    return text


def _wedged_review_reason(task: Task, reviewer: str) -> str:
    """What a firing says about a review with a name on it and nobody doing it (finding F154).

    Names the task, names the agent, and names the operator's own remedy -- `under_review`'s three
    exits are theirs alone, so a sentence that ended without one would leave them knowing something
    is wrong and not what to do about it.

    **Says nothing about a later firing.** The sentence this replaces promised that "the next firing
    picks up whatever finishes", which for this row can never come true: nothing is running, so
    nothing finishes, and every subsequent firing repeats the promise. A refusal that cannot be
    cleared by waiting must not suggest waiting.

    **Shortens the quoted title to fit `JOB_RUN_ERROR_SUMMARY_CHARS`.** This reaches
    `JobRun.error_summary` through the stall write, and `!r`'s escapes can grow a long title well
    past what the model-level fit would leave room for -- which would cut the remedy off the end
    instead (`a-refusal-names-a-remedy-that-works` D2). The title is what gives, not the remedy.
    """

    def _sentence(title: str) -> str:
        return (
            f"{reviewer} is named on {task.display_id} ({title!r}) as its reviewer and is not reviewing "
            f"it: no turn of theirs is running on that task and none queued for them will start "
            f"on its own. Nothing will move it on its own. "
            f"Ask {reviewer} again, review it yourself, or send it back with revision_needed."
        )

    title = task.title
    text = _sentence(title)
    while len(text) > JOB_RUN_ERROR_SUMMARY_CHARS and title:
        title = title[:-1]
        text = _sentence(title + "…")
    return text


def _landing_stall_reason(count: int) -> str:
    """What a documentless loop says when its finished work is waiting on the operator (D5).

    A queue-level stall rather than an `unstaffed` entry, because that is what it is: no step
    failed, and the loop is not short of an agent. It names the action, because the sentence it
    replaces named none and left the operator with nothing to do.
    """
    subject = "1 finished task is" if count == 1 else f"{count} finished tasks are"
    them = "it" if count == 1 else "them"
    return (
        f"loop queue is stalled: {subject} waiting for you to land {them}. A loop does not review "
        f"its own agent's work, so approving is what puts it in the product."
    )


def _held_landing_stall_reason(count: int) -> str:
    """What a loop says when its only open work is approved tasks whose landing is held.

    A held landing waits on the operator (land the batch with a reason, or fix main), so no agent
    turn can move it; the firing skips until it lands or comes back as work.
    """
    subject = (
        "1 approved task's landing is" if count == 1 else f"{count} approved tasks' landings are"
    )
    return (
        f"loop queue is stalled: {subject} held for you. Land the batch with a reason, or fix "
        f"main and retry it."
    )


def _not_landed_stall_reason(count: int) -> str:
    """What a loop says when its only open work is approved tasks whose landing ended without
    putting their work on main: they are not done, and only a retry of the landing moves them."""
    subject = "1 approved task did" if count == 1 else f"{count} approved tasks did"
    return (
        f"loop queue is stalled: {subject} not land on main. Retry the landing from the task, "
        f"or send the task back."
    )


async def _stall_reason_from_walk(
    session: AsyncSession,
    loop: Loop,
    gated: "list[tuple[Task, dependency_gate.DependencyRefusal]]",
    facts: "Optional[FiringFacts]" = None,
) -> Optional[str]:
    """`_loop_stall_reason`'s body, taking the walk's result instead of repeating it.

    Split out for `decide_firing`, which has already walked the queue to discover there was
    nothing to claim; asking `_first_startable_candidate` again purely to produce a sentence ran
    the entire dependency-gate walk a second time on exactly the firings that were doing no work.
    `_loop_stall_reason` is kept as the one-call form for callers that have not walked.
    """
    counts = await (facts or FiringFacts(session)).status_counts(loop)
    rows = [
        (task_status, count)
        for task_status, count in counts.items()
        if task_status not in TERMINAL_FOR_BINDING
    ]
    if not rows:
        return None

    if gated:
        unmet = [task for task, refusal in gated if refusal.unmet]
        rejected = [task for task, refusal in gated if refusal.rejected]
        parts = []
        if unmet:
            parts.append(f"{len(unmet)} still awaiting a prerequisite's approval")
        if rejected:
            parts.append(
                f"{len(rejected)} gated on a rejected prerequisite that will not clear on its own"
            )
        return "loop queue is stalled: " + "; ".join(parts)

    total = sum(count for _, count in rows)
    breakdown = ", ".join(f"{count} {status}" for status, count in sorted(rows))
    return f"loop queue is stalled: no claimable task among {total} open ({breakdown})"


async def finalize_job_run_for_conversation(
    session: AsyncSession, conversation_id: Optional[str], final_status: str
) -> None:
    """Flip a firing's `JobRun` out of "in progress" once its `Run` has ended (design D13,
    task A4.3). `conversation_id` is the only correlation `JobRun` and `Run` share — there is
    no direct foreign key (see `models.py`'s own comment on `JobRun.conversation_id`).

    Most runs are not job firings at all (a message or a delegation starts a `Run` too), so
    finding no matching row here is the common case, not an error. At most one `JobRun` should
    be "in_progress" for a given `conversation_id` at a time — a session-resuming job's earlier
    firings already reached a terminal status before this one was created — but the query still
    orders newest-first and takes one row rather than assuming that invariant holds.
    """
    if conversation_id is None:
        return
    result = await session.execute(
        select(JobRun)
        .where(JobRun.conversation_id == conversation_id, JobRun.status == "in_progress")
        .order_by(JobRun.fired_at.desc())
    )
    job_run = result.scalars().first()
    if job_run is not None:
        job_run.status = final_status


async def close_firings_left_without_input(
    session: AsyncSession, project_id: str, job_id: str
) -> int:
    """Stop *job_id*'s waiting firings that have nothing left to deliver (F625). Returns how many.

    A firing that waits (F596, F608) stays `in_progress` until the run carrying its entry ends.
    Withdrawn instead, that run never comes, so nothing resolved the firing. One is over when no
    entry of this job is queued in its conversation and no run there is live. Commits nothing: the
    caller's write is the occasion for it.
    """
    firings = (
        (
            await session.execute(
                select(JobRun).where(
                    JobRun.project_id == project_id,
                    JobRun.job_id == job_id,
                    JobRun.status == "in_progress",
                )
            )
        )
        .scalars()
        .all()
    )
    closed = 0
    for firing in firings:
        if firing.conversation_id is None:
            continue
        queued = (
            await session.execute(
                select(InboundQueueEntry.id)
                .where(
                    InboundQueueEntry.conversation_id == firing.conversation_id,
                    InboundQueueEntry.job_id == job_id,
                    InboundQueueEntry.state == "queued",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        live = (
            await session.execute(
                select(Run.id)
                .where(Run.conversation_id == firing.conversation_id, Run.status == "running")
                .limit(1)
            )
        ).scalar_one_or_none()
        if queued is None and live is None:
            firing.status = "stopped"
            firing.error_summary = "its queued message was withdrawn before a turn delivered it"
            closed += 1
    return closed


# Consumer-side cap on a rendered checkpoint's contribution to a briefing (design D5). A
# checkpoint body is already a bounded generator-side summary
# (`checkpoint_generation._TRANSCRIPT_CHAR_LIMIT`), so this budget is far smaller: 4,000
# characters comfortably fits one well-formed checkpoint in full, with room left for the claimed
# task and queue summary around it, and only ever truncates the pathological case (a checkpoint
# that failed to stay terse), never the common one.
_LOOP_BRIEFING_CHECKPOINT_CHARS = 4_000


_PENDING_EDIT_COLUMNS = (
    "pending_agent",
    "pending_purpose",
    "pending_stop_at",
    "pending_stop_when_queue_empties",
    "pending_edit_actor",
    "pending_edit_at",
)


def _stage_pending_loop_edit(
    loop: Loop, job: AIJob, *, agent_archived: bool = False
) -> Optional[dict]:
    """Move a staged edit (design D11, task A2.2) from `loop`'s pending_* columns onto its live
    fields, in memory only — no commit, no event. Returns the audit payload for
    `_emit_loop_edit_applied` below, or `None` if nothing was staged.

    Applied once, at the very top of `_do_fire_job`'s handling of *loop* — before
    `_loop_stop_reason` and before `_compose_loop_briefing` are ever consulted, so both see the
    loop's current definition rather than one waiting on the firing after next. Deliberately does
    not commit or persist an event itself: `_do_fire_job` is about to mutate `run`'s status too,
    and a premature commit here would write that row to the database mid-update (transiently
    "fired" before a stop check turns it "skipped" moments later) — the caller commits everything
    together once its own branch knows the firing's final outcome, then calls
    `_emit_loop_edit_applied`.

    A firing already under way when the edit was staged (task A2.3) is unaffected by construction:
    `_do_fire_job` loads and applies pending edits exactly once, at the start of its own firing —
    nothing re-reads `loop.purpose`/`loop.stop_at`/`loop.stop_when_queue_empties` mid-turn, so a
    `PATCH` landing while an agent is still working on this firing only ever affects the *next*
    one.
    """
    if loop.pending_edit_at is None:
        return None

    changes: dict[str, Any] = {}
    if loop.pending_purpose is not None:
        changes["purpose"] = {"from": loop.purpose, "to": loop.pending_purpose}
        loop.purpose = loop.pending_purpose
    if loop.pending_stop_at is not None:
        changes["stop_at"] = {
            "from": loop.stop_at.isoformat() if loop.stop_at else None,
            "to": loop.pending_stop_at.isoformat(),
        }
        loop.stop_at = loop.pending_stop_at
    if loop.pending_stop_when_queue_empties is not None:
        changes["stop_when_queue_empties"] = {
            "from": loop.stop_when_queue_empties,
            "to": loop.pending_stop_when_queue_empties,
        }
        loop.stop_when_queue_empties = loop.pending_stop_when_queue_empties

    if loop.pending_agent is not None:
        if agent_archived:
            # Archived while it waited: the rest of the edit applies, and the drop is recorded.
            changes["agent_dropped"] = {"name": loop.pending_agent, "reason": "archived"}
        elif loop.pending_agent != job.agent:
            changes["agent"] = {"from": job.agent, "to": loop.pending_agent}
            job.agent = loop.pending_agent
            # A session of the old agent must not follow the job to the new one (nothing in the Hub
            # writes this column today, so this keeps it honest rather than fixing a live hazard).
            job.last_session_id = None
            if loop.control == "creator":
                # A delegation to A is not a delegation to B: control returns to the operator.
                loop.control = None
                changes["control"] = {"from": "creator", "to": "operator"}

    actor = loop.pending_edit_actor
    staged_at = loop.pending_edit_at

    # Cleared in memory only, as *committed* values: the ORM must not flush these NULLs from this
    # possibly stale copy over an edit staged since the loop was loaded (F457). The rows are
    # cleared by `_release_staged_edit`, conditionally on the marker this copy loaded.
    for column in _PENDING_EDIT_COLUMNS:
        set_committed_value(loop, column, None)

    return {
        "id": loop.id,
        "project_id": loop.project_id,
        "actor": actor,
        "staged_at": staged_at.isoformat() if staged_at else None,
        "changes": changes,
    }


async def _release_staged_edit(session: AsyncSession, loop: Loop, payload: dict) -> None:
    """Clear the pending columns of the edit `_stage_pending_loop_edit` applied, but only if the
    row still holds the edit that was loaded (F457).

    An edit staged between the firing's load and its commit has a newer `pending_edit_at`; the
    conditional UPDATE then matches nothing and leaves that edit staged for the next firing. The
    loop's pending attributes are re-read in that case so nothing later in this firing sees the
    cleared copy. No commit: the statement joins the caller's transaction.
    """
    staged_at = datetime.fromisoformat(payload["staged_at"])
    with session.no_autoflush:
        released = await session.execute(
            update(Loop)
            .where(Loop.id == loop.id, Loop.pending_edit_at == staged_at)
            .values(dict.fromkeys(_PENDING_EDIT_COLUMNS))
            .execution_options(synchronize_session=False)
        )
        if released.rowcount == 0:
            await session.refresh(loop, list(_PENDING_EDIT_COLUMNS))


async def _stage_and_release_loop_edit(
    session: AsyncSession, loop: Loop, job: AIJob, *, agent_archived: bool
) -> Optional[dict]:
    """`_stage_pending_loop_edit` plus the conditional clear of the staged row."""
    payload = _stage_pending_loop_edit(loop, job, agent_archived=agent_archived)
    if payload is not None:
        await _release_staged_edit(session, loop, payload)
    return payload


async def agent_unfirable_reason(
    session: AsyncSession, project_id: str, agent: str
) -> Optional[str]:
    """Why a firing for *agent* could only be refused at the trigger, or `None` when it can go.

    A name with no `Agent` row (a session sync deleted it) and an archived agent are the two cases
    `_trigger_agent_directly` turns away. Asked before a firing writes its entry and conversation
    (F925): the refusal used to come after both, leaving a queued entry that the next agent of the
    name received and ran. `run_job` asks it again to answer a failed press with 409.
    """
    from .api.v1.agent_trigger import _archived_to_trigger, _not_an_agent_to_trigger

    row = (
        await session.execute(
            select(Agent.lifecycle).where(Agent.project_id == project_id, Agent.name == agent)
        )
    ).first()
    if row is None:
        return _not_an_agent_to_trigger(agent)
    if row[0] == "archived":
        return _archived_to_trigger(agent)
    return None


class _AgentNotFirableError(Exception):
    """The firing's agent is gone or archived; the message is the sentence for the `failed` row."""


async def _agent_archived(session: AsyncSession, project_id: str, name: str) -> bool:
    """Whether an `Agent` row with this name reads archived: the one state the PATCH check refuses
    positively, and so the one a staged agent is dropped for at application. A name with no row is
    applied, on the same lenient terms as that check."""
    lifecycle = (
        await session.execute(
            select(Agent.lifecycle).where(Agent.project_id == project_id, Agent.name == name)
        )
    ).scalar_one_or_none()
    return lifecycle == "archived"


async def _jobs_with_active_firing(session: AsyncSession, job_ids: "Iterable[str]") -> "set[str]":
    """The subset of *job_ids* with a firing under way: a `JobRun` `in_progress` whose conversation
    has a `Run` `running`. One statement for the panel's "Running now" (`_batch_loop_summaries`)
    and the tick's decision to apply a staged edit early, so the two cannot disagree. It lives here
    because `api/v1/jobs.py` imports this module at module level.
    """
    ids = list(job_ids)
    if not ids:
        return set()
    result = await session.execute(
        select(JobRun.job_id)
        .join(
            Run,
            (Run.conversation_id == JobRun.conversation_id) & (Run.status == "running"),
        )
        .where(JobRun.job_id.in_(ids), JobRun.status == "in_progress")
        .distinct()
    )
    return {job_id for (job_id,) in result.all()}


async def _agent_for_next_firing(
    session: AsyncSession, loop: Loop, job_agent: str, firing_active: bool
) -> str:
    """Who the next firing is for: the staged agent when a staged edit will be applied before the
    tick asks anything (no firing active, and the agent not archived meanwhile), else *job_agent*.
    The summary and `_do_fire_job` decide on these same terms."""
    if (
        loop.pending_edit_at is not None
        and loop.pending_agent
        and not firing_active
        and not await _agent_archived(session, loop.project_id, loop.pending_agent)
    ):
        return loop.pending_agent
    return job_agent


async def _apply_staged_edit_if_idle(
    session: AsyncSession, loop: Loop, job: AIJob
) -> Optional[dict]:
    """Apply a staged edit in memory, only when no firing of *job* is active (D2a)."""
    if loop.pending_edit_at is None:
        return None
    if job.id in await _jobs_with_active_firing(session, [job.id]):
        return None
    return await _stage_and_release_loop_edit(
        session,
        loop,
        job,
        agent_archived=bool(loop.pending_agent)
        and await _agent_archived(session, job.project_id, loop.pending_agent),
    )


async def _emit_loop_edit_applied(
    session: AsyncSession, payload: dict, *, accepted: bool = False
) -> None:
    """Persist and broadcast the audit event (task A2.5) for a pending edit
    `_stage_pending_loop_edit` already applied in memory. Called only after the caller's own
    commit has landed `run`'s final status, so this never forces an early, partial commit.

    `accepted`: that commit also queued the firing's entry (F349, design D6), so the event is
    written in its own session and a failure to write it is logged, never raised: the firing is
    work by then, and must not be recorded as failed because its audit line was not.
    """
    actor = payload["actor"]
    agent = None if actor in (None, "operator") else actor
    if accepted:
        await persist_accepted_event(
            payload["project_id"], "loop_edit_applied", payload, agent=agent, loop_id=payload["id"]
        )
    else:
        await persist_event(
            session,
            payload["project_id"],
            "loop_edit_applied",
            payload,
            agent=agent,
            loop_id=payload["id"],
        )
    await sse_manager.broadcast(payload["project_id"], "loop_edit_applied", payload)


async def _review_unstaffed_already_stands(
    session: AsyncSession, loop: Loop, task_id: str, reason: str
) -> bool:
    """Whether the newest `review_unstaffed` for this task already says exactly this.

    Narrower than `_stall_run_to_increment`'s equivalent check, and in one direction only: the
    query is scoped to this **task's own** newest record, not the loop's -- two tasks stuck at
    once no longer share a single "already stands" verdict just because one of them fired more
    recently (F365; `a-refusal-names-a-remedy-that-works` design D3). It does **not** detect a
    condition that cleared and came back with the same reason: there is no "cleared" event to mark
    the gap, so a task whose newest record still reads this reason looks unbroken-standing whether
    the condition was continuous or recurred. That narrower rule -- newest-for-this-task, not
    newest-for-any-change -- is what this actually implements; REV's item 10 leaves the gap open.
    """
    from .db.models import EventLog

    latest = (
        (
            await session.execute(
                select(EventLog)
                .where(EventLog.project_id == loop.project_id)
                .where(EventLog.event_type == "review_unstaffed")
                .where(EventLog.loop_id == loop.id)
                .where(EventLog.data["task_id"].as_string() == task_id)
                .order_by(EventLog.timestamp.desc(), EventLog.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if latest is None:
        return False
    data = latest.data or {}
    return data.get("reason") == reason


async def _emit_review_unstaffed(
    session: AsyncSession,
    job: AIJob,
    loop: Loop,
    task_id: str,
    reason: str,
) -> None:
    """Surface a review the ladder could not staff (`loop-becomes-a-flow` design D4 rung 3, and
    rung 1b).

    Follows the same persist-and-broadcast pattern the loop stop path uses, for the same reason: an
    operator watching the app should learn this without going to look for it, and the persisted row
    is what makes it survive a page they were not on.

    **It does not touch the job.** Not `enabled`, not the schedule, not `stop_reason`. This is the
    2026-08-20 skip-versus-stop reasoning applied to a third case: unstaffable is a condition the
    operator resolves — by adding an agent, freeing one, or fixing a name in a document — and every
    one of those is a change the *next* firing should pick up by itself. `remove_job` is not undone
    by any of them.

    Emitted whatever else the firing goes on to do, including when it claims other work. A review
    nobody can take is a fact about the queue rather than about this tick, and a firing that quietly
    did something else instead would leave the operator with a queue that never finishes and no
    indication why.

    **Once per fact, not once per tick** (finding F154). This used to emit on every firing, which
    was tolerable while the population was transient -- an unstaffable review clears the moment an
    agent frees up. F154's population cannot clear without the operator, so at a five-minute
    cadence the same unchanged sentence would arrive twelve times an hour forever, burying the
    events that carry news. That is the harm `agent-loops`' *"A firing that does not fire records
    only what is new"* already names, and `_stall_run_to_increment` above is the same rule applied
    to the `JobRun` row: compare the standing record's reason and stay silent when it has not
    moved. A changed reason emits again, because a condition that changed shape is news.
    """
    if await _review_unstaffed_already_stands(session, loop, task_id, reason):
        return
    payload = {
        "job_id": job.id,
        "job_name": job.name,
        "loop_id": loop.id,
        "task_id": task_id,
        "reason": reason,
    }
    await persist_event(
        session,
        job.project_id,
        "review_unstaffed",
        payload,
        agent=job.agent,
        loop_id=loop.id,
    )
    await sse_manager.broadcast(job.project_id, "review_unstaffed", payload)


async def _briefing_checkpoint(
    session: AsyncSession, loop: Loop, task: Optional[Task], *, is_review: bool
) -> Optional[Checkpoint]:
    """The checkpoint a turn is briefed from.

    Two questions, not one (finding F44). An ordinary continuation turn asks "what did this loop
    last do", and `latest_checkpoint_for_loop` answers it -- that is what its docstring reasons
    about, and it stays correct here.

    A **review** turn asks something else: "what did the author of *this task* leave me". Those
    were the same row only while a loop ran one agent at a time, where the newest checkpoint is by
    construction the previous firing's. A flow running three agents concurrently breaks the
    identity, and the reviewer of task X would be briefed with whoever finished last -- measured on
    the live database as two firings in three carrying the wrong author's work.

    Falls back to the loop's latest when the author left no checkpoint, rather than briefing with
    nothing: an agent that recorded no notes generates no handover checkpoint by design (F43's
    gate), and the loop's own account of itself is still better context than an empty section. The
    fallback is what makes this no worse than the previous behaviour in the case it cannot improve.
    """
    if is_review and task is not None:
        by_author = await checkpoint_by_task_author(session, task.id, loop_id=loop.id)
        if by_author is not None:
            return by_author
    return await latest_checkpoint_for_loop(session, loop.id)


def _briefing_completion_lines(task: Task, *, is_flow: bool) -> list[str]:
    """What finishing this task is, named as a call rather than left to be inferred (F140).

    **The hops come from the status, not from a two-case branch.** A firing claims from any status
    in `BAND_AGENT_ACTIONABLE`, and `enter_selected_task` moves only `pending -> assigned` -- so a
    task returned for revision arrives here at `revision_needed`, from which `TRANSITIONS` offers
    `in_progress` and nothing else but operator rejection. Naming `completed` as the next call from
    either `assigned` or `revision_needed` would describe a call the machine refuses, which is the
    defect this whole change exists to remove.

    `submit_checkpoint_notes` is asked for **here** rather than in the tier paragraph, beside the
    transition that delivers it. The old wording asked for notes "somebody else reads it", and
    nobody did: `consider_handover` declines unless the run recorded a `completed` transition, so
    every note written by a run whose task never moved was recorded and never consumed.
    """

    def move(status: str) -> str:
        return f'`update_task("{task.display_id}", status="{status}")`'

    sentence = "**Finishing means moving the task.**"
    if task.status == "in_progress":
        sentence += f" It is `in_progress` now; call {move('completed')} when the work is done."
    else:
        sentence += (
            f" It is `{task.status}` now; call {move('in_progress')} when you start and "
            f"{move('completed')} when the work is done."
        )
    sentence += (
        " Nothing else moves it, and a turn that ends with the task unmoved leaves the next "
        "firing to claim the same task and ask somebody to do the same work again."
    )
    if task.status == "revision_needed":
        sentence += (
            " It was sent back, so completing it with no change of its own is refused. If it "
            "cannot proceed without other work, do not complete it unchanged: hand it to its "
            f'checker naming the blocker with `update_task("{task.display_id}", '
            'status="completed", blocker="<what blocks it>")` -- no check runs, and the checker '
            "files that work as a prerequisite or sends it back."
        )
    if is_flow:
        sentence += (
            " Record what whoever checks this work will need before you move it, with "
            "`submit_checkpoint_notes(intent, suspicions, warnings)` -- those notes are delivered "
            "only when the task reaches `completed`."
        )
    return [sentence, ""]


async def _briefing_revision_lines(session: AsyncSession, task: Task) -> list[str]:
    """Why a task sent back for revision came back (F504).

    The rework brief used to carry only the task's original description, so an author whose task
    came back over a merge conflict re-ran its green tests, completed the same commit again, and
    met the same refusal. Two sources, both read at briefing time: the reviewer's verdict notes,
    which `task.notes` still holds because the author has not written over them yet, and whether
    the task's own branch merges into the main branch now — measured, because main moves while a
    task waits. Never raises: a brief that cannot say why still says what to do.
    """
    if task.status != "revision_needed":
        return []
    import asyncio
    import json

    from . import requirement_gate, task_integration

    by = await session.scalar(
        select(TaskTransition.actor_agent)
        .where(TaskTransition.task_id == task.id, TaskTransition.to_status == "revision_needed")
        .order_by(TaskTransition.sequence.desc())
        .limit(1)
    )
    lines = ["## Why it came back", ""]
    notes = task.notes if isinstance(task.notes, str) else json.dumps(task.notes)
    if task.notes and notes.strip():
        lines.append(f"{by or 'The reviewer'} sent it back with these notes:")
        lines.append("")
        lines.extend(f"> {line}" for line in notes.strip().splitlines())
        lines.append("")
    try:
        situation = await requirement_gate.merge_situation(session, task)
        tip = (
            await asyncio.to_thread(task_integration.task_branch_tip, situation.root, task.id)
            if situation is not None
            else None
        )
        conflicts = (
            await asyncio.to_thread(
                task_integration.would_conflict, situation.root, tip, situation.main_branch
            )
            if situation is not None and tip
            else []
        )
    except Exception:  # noqa: BLE001 -- the brief goes out without the measurement
        logger.warning("could not check whether %s still merges", task.id, exc_info=True)
        conflicts = []
    if conflicts:
        assert situation is not None
        lines.append(
            f"This task's branch no longer merges into {situation.main_branch}: "
            f"{', '.join(conflicts)}. Other work has landed there since. Merge "
            f"{situation.main_branch} into this task's branch, keep both sides, run the tests, "
            "and record the evidence again on the resolved commit — evidence on the old commit "
            "names work that cannot merge."
        )
        lines.append("")
    if len(lines) == 2:
        lines.append(
            f"{by or 'The reviewer'} left no notes. Read the task's history with `task_history` "
            "before starting."
        )
        lines.append("")
    return lines


async def _briefing_verdict_lines(session: AsyncSession, task: Task, *, agent: str) -> list[str]:
    """How a review turn ends, on the channel that drives tool calls.

    Deliberately duplicated with `api/v1/agents.py`, which says the same thing in the turn context
    (the F45 fix). F140 measured that agents call the tool the *briefing* names and skip the one
    named only in the inventory; F45 measured the other side -- with the context channel already
    saying how, no flow-dispatched reviewer had ever recorded a verdict. The two must agree, so the
    wording here is the context channel's rather than a second phrasing of it.

    The commit under review is **not** named. It is resolved one step later, at spawn, by
    `commit_for_task_review`; naming it here would be a second copy of a fact that can disagree
    with the checkout the reviewer is standing in, which is the case `ReviewContext.work_moved`
    already exists to handle on the channel that resolved it.

    **The evidence gate is named beside the verdict** (F357), by the same shared sentence the
    context channel uses, keyed on the reviewing *agent*'s grant.
    """
    from . import review_turn
    from .spec_lifecycle import Actor

    lines = [
        # `under_review`, not `task.status`: the dispatch stages the review before the turn
        # starts, or the turn does not start (D6 of `a-flow-stages-its-review-in-the-dispatch`),
        # and from `completed`, where the firing composes this, neither verdict is a legal edge.
        "**End the review with a verdict, using `update_task`.** The task is `under_review`: "
        "set it to `approved` if the work is right, or `revision_needed` if it is not. Leaving "
        "it where it is ends your turn without a review having happened, and the work waits for "
        "a person.",
        "",
    ]
    may_decide = await requirement_evidence.may_accept(
        session, task.project_id, Actor(kind="agent", name=agent)
    )
    gate = await review_turn.verdict_evidence_sentence(session, task, may_decide=may_decide)
    if gate:
        lines.extend([gate, ""])
    return lines


async def _briefing_evidence_lines(
    session: AsyncSession, task: Task, *, is_review: bool
) -> list[str]:
    """The requirements this task serves, by identifier, or nothing at all.

    Named from the link table rather than described in general, because an agent told to record
    evidence against a requirement that does not exist is refused when it follows the instruction
    (the agent route answers `404` for an unknown identifier), and a document-less loop has no
    requirements at all.

    Worded to survive `approval-refuses-unaccepted-evidence`. `record_evidence`'s own tool-surface
    line says approving a task integrates nothing until evidence is accepted; that is true today
    and false the moment approval is refused outright instead. What holds under both regimes is
    that the row enters `awaiting` and somebody else decides on it.
    """
    if is_review:
        # A reviewer records a verdict, not evidence for work it did not do.
        return []
    requirements = await requirement_links.for_task(session, task.id)
    if not requirements:
        return []
    named = ", ".join(f"`{row.identifier}`" for row in requirements)
    first = requirements[0].identifier
    each = "each one" if len(requirements) > 1 else "it"
    return [
        f"**This task serves {named}.** Record what demonstrates {each} with "
        f'`record_evidence("{first}", summary)`. What you record enters `awaiting`: somebody '
        "else decides on it, and the work cannot land until they do.",
        "",
    ]


async def _compose_loop_briefing(
    session: AsyncSession,
    loop: Loop,
    claimed_task: Optional[Task],
    prior_checkpoint: Optional[Checkpoint],
    *,
    is_review: bool,
    agent: str,
    pack: Optional[context_pack.Pack] = None,
) -> str:
    """The context a loop firing gets ahead of the operator's own message (design D5): purpose,
    the claimed queue item, the prior firing's checkpoint if one exists, and a one-line queue
    summary — in that order. A prefix, never a replacement: `_do_fire_job` puts `job.message`
    after this unchanged, so the operator's own message template still reads exactly as authored.

    **The tier statement leads, as of `loop-becomes-a-flow` group 8 (design D8).** An agent inside a
    flow did not choose to be there and has no reason to ask, so it is told here — the one place it
    reliably reads. D8 rejected a tool to ask with the reason that "an agent that does not know to
    ask never asks", which is how the self-messaging capability stayed invisible for a month.

    It sits *above* the checkpoint deliberately. §257's fixed bound applies to prior checkpoint
    content, and an oversized checkpoint is truncated in place; a statement placed after it would
    survive or not depending on how much the previous agent wrote, which is the one thing an
    instruction about stopping must not depend on.

    **What separates the two wordings is what is true, not which tool created the loop.** So "finish and stop" is stated for *all* of them, because it is true of all of them,
    and only a flow is told its work comes from a document and will be reviewed by somebody else.
    Telling a single-agent loop that somebody will review its work is the false claim task 8.2
    exists to prevent, and it is false for a document-less loop that happens to be alone in its
    project. See `design.md`'s open question on whether the tier should gate behaviour at all.

    **That used to rest on `decide_firing` consulting nothing, and no longer does**
    (`approval-waits-for-the-turn-to-end`, design D5). Its review arm is now reached only by a
    loop that declares a document, so the wording above is not merely *true of* a documentless
    loop — it is what the scheduler does. The `is_review` arm below stays reachable for one
    anyway: the F70 recovery carries a wedged `under_review` row to the ladder whatever the
    loop declares, and a reviewer staffed that way reads this briefing.

    **`is_review` is the third statement of that same rule** (`a-flow-briefing-names-its-contract`,
    F143). It used to be computed at both call sites, passed to `_briefing_checkpoint` on one line
    and dropped on the next, so a reviewer received the implementation briefing verbatim -- *"Finish
    the task below and stop"* followed by the implementation description -- while the turn context
    said *"You are reviewing someone else's work, not doing your own."* An agent measured on
    2026-08-30 wrote *"This is confusing"* into its own transcript and resolved it correctly by
    luck; the other resolution is a reviewer that re-implements the work it was meant to check and
    approves its own edit. Keyword-only and **without a default**, like `_briefing_checkpoint`
    above: a default would let a future call site reintroduce exactly that.

    **What finishing is, said here rather than left to the tool inventory** (F140). The briefing
    named `submit_checkpoint_notes`, which both measured agents called, and never named
    `update_task`, which neither did -- so no task reached `completed`, no reviewer was ever
    staffed, `stop_when_queue_empties` could not fire, and the flow re-briefed both agents for
    finished work on every firing. `update_task` was in the context channel's tool inventory the
    whole time; an inventory says a capability exists, and this says that using it is how the
    firing's work is concluded. Stated for a loop as well as a flow, because the lifecycle is the
    same in both -- but *what completing causes* is stated only where it is true, which is the same
    split the tier statement above already draws.

    **`pack` is the caller's** (`each-task-s-briefing-carries-the-few-items-that-matter`, D2, D7):
    chosen by `context_pack.for_briefing` before the queue entry exists, rendered here only through
    `context_pack`'s renderers, and recorded by the caller against the entry it then writes. None
    renders no lessons section.
    """
    lines: list[str] = ["# Loop briefing", ""]

    if loop.spec_document_id:
        lines.append(
            "This is a **flow**: the queue below was decomposed from a specification document, "
            "and its tasks are worked by whichever agents are free. Finished work is claimed for "
            "review by an agent other than the one that did it."
        )
        lines.append("")
        if is_review:
            lines.append(
                "**This turn is a review.** Somebody else finished the task below; you are "
                "checking their work, not doing it. Do not pick up anything else — routing is "
                "the flow's job, and the next firing decides who does what."
            )
        else:
            lines.append(
                "**Finish the task below and stop.** Do not pick up the next item and do not hand "
                "the work to anyone — routing is the flow's job, and the next firing decides who "
                "does what."
            )
        lines.append("")
    else:
        if is_review:
            lines.append(
                "**This turn is a review.** Somebody else finished the task below; you are "
                "checking their work, not doing it. Do not pick up the next item — the next "
                "firing claims it."
            )
        else:
            lines.append(
                "**Finish the task below and stop.** Do not pick up the next item — the next "
                "firing claims it."
            )
        lines.append("")

    # **The contract, stated where the agent reads it** (F140/F143). Above `Purpose:` and above the
    # prior checkpoint for the same reason the tier statement is: §257 truncates checkpoint content
    # in place, and an instruction about how a turn ends must not survive or not depending on how
    # much the previous agent happened to write.
    if claimed_task is not None:
        lines.extend(
            await _briefing_verdict_lines(session, claimed_task, agent=agent)
            if is_review
            else _briefing_completion_lines(claimed_task, is_flow=bool(loop.spec_document_id))
        )
        lines.extend(await _briefing_evidence_lines(session, claimed_task, is_review=is_review))
        if is_review:
            from . import review_turn

            lines.extend([*review_turn.findings_lines(claimed_task), ""])
            duty = await review_turn.test_duty_lines(session, claimed_task)
            if duty:
                lines.extend([*duty, ""])
            # The pre-mortem's findings, for the reviewer to name the one a send-back matches
            # (`the-pre-mortem-is-grounded-in-this-project-s-past-failures`, FR-7).
            from . import pre_mortem

            lines.extend(await pre_mortem.review_lines(session, claimed_task))
            # The lessons the builder was shown, to check they were followed (`each-task-s-
            # briefing-carries-the-few-items-that-matter`, FR-7, D7).
            lines.extend(context_pack.lines_for(pack, is_review=True))
        if not is_review:
            lines.extend(await _briefing_revision_lines(session, claimed_task))
            # What running siblings share with this task (`parallel-tasks-see-what-their-siblings-
            # changed`, D8): after the revision lines, information only.
            from . import sibling_awareness

            lines.extend(await sibling_awareness.briefing_lines(session, claimed_task))
            # The lessons chosen for this build, after the sibling lines and apart from them
            # (FR-4, FR-6).
            lines.extend(context_pack.lines_for(pack, is_review=False))

    if loop.purpose:
        lines.append(f"Purpose: {loop.purpose}")
        lines.append("")

    if claimed_task is not None:
        if is_review:
            lines.append(f"## Under review: {claimed_task.title}")
            lines.append("")
            lines.append(
                "What the author was asked to build. This is the standard you check their work "
                "against, not an instruction to you."
            )
            lines.append("")
        else:
            lines.append(f"## Current task: {claimed_task.title}")
            lines.append("")
        if claimed_task.description:
            lines.append(claimed_task.description)
            lines.append("")
        criteria = claimed_task.acceptance_criteria or []
        if criteria:
            lines.append("Acceptance criteria:")
            lines.extend(f"- {criterion}" for criterion in criteria)
            lines.append("")

    if prior_checkpoint is not None:
        # Reuses the same rendering a human reader gets (`render_checkpoint`) rather than
        # inventing a second serialisation of the same data (design D5). Truncated from the end
        # on overflow — re-ordering `render_checkpoint`'s own section order to drop the oldest
        # content first would only matter for the rare pathological case this cap exists to
        # bound, not worth the complexity for it.
        rendered = render_checkpoint(prior_checkpoint)
        if len(rendered) > _LOOP_BRIEFING_CHECKPOINT_CHARS:
            rendered = rendered[:_LOOP_BRIEFING_CHECKPOINT_CHARS]
        lines.append("## Prior checkpoint")
        lines.append("")
        lines.append(rendered)
        lines.append("")

    if is_review and claimed_task is not None:
        # F423: the author's notes whose handover was declined (no checkpoint runner, spend gate)
        # were never consumed into a checkpoint, so the fallback above briefed the reviewer with
        # the loop's latest -- some other task's -- or nothing. Keyed to *this* task and handed
        # over as written; left unconsumed, because a re-fired review of the same task needs them
        # again and `consume_note` names a checkpoint that does not exist here.
        left_behind = await pending_note_for_task(session, claimed_task.id)
        if left_behind is not None:
            lines.append("## What the author left for you")
            lines.append("")
            lines.append(format_notes(left_behind))
            lines.append("")

    # Same per-status group-by `_batch_loop_summaries` already computes (`api/v1/jobs.py:136-143`)
    # recomputed directly here rather than imported — L6's own precedent already rejected an
    # api-layer-to-scheduler cross-import for a similarly small query. Bucketed into open/done
    # using the same `TERMINAL_FOR_BINDING` split `_loop_stop_reason` above already uses to decide
    # whether this loop's queue is empty, rather than a second, differently-drawn line.
    counts_result = await session.execute(
        select(Task.status, func.count()).where(Task.loop_id == loop.id).group_by(Task.status)
    )
    open_count = 0
    done_count = 0
    for task_status, count in counts_result.all():
        if task_status in TERMINAL_FOR_BINDING:
            done_count += count
        else:
            open_count += count
    lines.append(f"Queue: {open_count} open, {done_count} done")
    lines.append("")

    if is_review:
        # `_do_fire_job` and `_stage_selection` both deliver `job.message` immediately after this,
        # and it is authored once for every firing -- in F143's own transcript a reviewer was
        # handed "Work the task you have been given. Keep the edit minimal." right here. The
        # message is never rewritten: it is the durable record of what its author said. Said as a
        # statement of what the text *is*, never as an instruction to disregard it, because a
        # loop's message may itself be written to address a review, and that instruction would be
        # wrong exactly where its author thought hardest.
        lines.append(
            "Below this line is the loop's standing message, delivered on every firing. It was "
            "not written for this turn in particular."
        )
        lines.append("")

    return "\n".join(lines)


# Singleton scheduler instance
_scheduler_instance: Optional["JobScheduler"] = None


def get_scheduler() -> Optional["JobScheduler"]:
    """Get the global scheduler instance."""
    return _scheduler_instance


async def _scheduled_job_runner(job_id: str) -> None:
    """What every scheduled firing calls: it looks the job up again rather than closing over it,
    so a firing always acts on the row as it stands, not as it stood when it was registered."""
    scheduler = get_scheduler()
    if scheduler:
        await scheduler._fire_job_by_id(job_id)


async def _outcome_for_conversation(
    project_id: str, result: "ScheduleResult", conversation_id: str
) -> "ScheduleResult":
    """What became of *conversation_id*'s input in the pass that answered *result*.

    With the project's switch off a pass starts at most one turn and its answer is the firing's.
    With it on (FR-4) one pass starts every conversation of the agent that can start, so a firing
    giving one agent two tasks may find its second turn already started by the pass it ran for
    the first, perhaps already finished, and its own pass then answering "queue is empty". The
    pass's answer for the conversation stands where it has one; a conversation it does not name
    whose input became a run began its turn in an earlier pass.
    """
    if result.by_conversation is None:
        return result
    if conversation_id in result.by_conversation:
        return result.by_conversation[conversation_id]
    async with async_session_factory() as session:
        began = (
            await session.execute(
                select(Run.id)
                .where(Run.project_id == project_id, Run.conversation_id == conversation_id)
                .limit(1)
            )
        ).scalar_one_or_none()
    if began is not None:
        return type(result)(waiting_reason=None, terminal_failure=False)
    return result


class JobScheduler:
    """Wraps APScheduler for AI Job execution."""

    def __init__(self) -> None:
        self.scheduler: Optional[Any] = None
        self._job_id_map: dict = {}  # job_id -> apscheduler_job_id
        self._fire_locks: "Dict[str, asyncio.Lock]" = {}

    async def start(self) -> None:
        """Start the scheduler and load all enabled jobs from DB.

        **The job store is in memory, and must stay there (F351).** It used to be APScheduler's
        `SQLAlchemyJobStore` on a second, synchronous engine pointed at this same SQLite file, and
        APScheduler drives its store synchronously on the event loop — on `add_job`, and on every
        firing (`_process_jobs` → `jobstore.update_job`). Any other session holding a write lock at
        that instant needs one more `await` to commit, which the blocked loop can never give it, so
        the store waited out SQLite's 5 s busy timeout and failed with `database is locked`:
          - at registration, the job was lost — enabled in `ai_jobs`, absent from the scheduler,
            never firing (an agent's `create_flow`, made mid-turn while its own output was being
            written, measured live: 6.3 s between the job row and its `job_created` event);
          - at a firing, the exception escaped `AsyncIOScheduler.wakeup` before `_start_timer`
            re-armed, and the scheduler stopped waking **for every job** (reproduced: one
            collision, then no firing in 20 s; the memory store fired 10/10).

        Nothing is lost by keeping it in memory: `ai_jobs` is the source of truth, and this method
        re-registers every enabled job from it on each start. The one thing the database store did
        that this does not is catch up a firing missed while the Hub was down, within the 60 s
        `misfire_grace_time` — and a restarted Hub fires at the next slot instead.
        """
        from apscheduler.jobstores.memory import MemoryJobStore
        from apscheduler.schedulers.asyncio import AsyncIOScheduler

        self.scheduler = AsyncIOScheduler(
            jobstores={"default": MemoryJobStore()},
            job_defaults={
                "misfire_grace_time": 60,
                "coalesce": True,
            },
            timezone="UTC",  # Use UTC for consistent scheduling
        )

        self.scheduler.start()

        # Load enabled jobs from DB. Not an archived one: a Hub before F222 could leave a job both
        # enabled and archived, and registering it would fire work nobody can see.
        async with async_session_factory() as session:
            q = select(AIJob).where(
                AIJob.enabled == True, AIJob.archived_at.is_(None)  # noqa: E712
            )
            result = await session.execute(q)
            jobs = result.scalars().all()

            for job in jobs:
                await self.add_job(job)

        logger.info(f"JobScheduler started with {len(jobs)} job(s)")

    async def shutdown(self) -> None:
        """Shutdown the scheduler."""
        if self.scheduler:
            self.scheduler.shutdown(wait=False)
            logger.info("JobScheduler shutdown")

    async def add_job(self, job: AIJob) -> bool:
        """Add a job to the scheduler."""
        if not self.scheduler:
            return False

        try:
            from apscheduler.triggers.cron import CronTrigger

            # Parse cron expression
            cron_parts = job.cron.split()
            if len(cron_parts) != 5:
                logger.error(f"Invalid cron expression for job {job.id}: {job.cron}")
                return False

            trigger = CronTrigger(
                minute=cron_parts[0],
                hour=cron_parts[1],
                day=cron_parts[2],
                month=cron_parts[3],
                day_of_week=cron_parts[4],
                timezone="UTC",  # Use UTC for consistent scheduling
            )

            # Add job to scheduler
            aps_job = self.scheduler.add_job(
                func=_scheduled_job_runner,
                trigger=trigger,
                id=job.id,
                args=[job.id],
                replace_existing=True,
            )

            self._job_id_map[job.id] = aps_job.id
            logger.debug(f"Added job {job.id} to scheduler")
            return True

        except Exception as e:
            logger.error(f"Failed to add job {job.id} to scheduler: {e}")
            return False

    async def update_job(self, job: AIJob) -> bool:
        """Update a job in the scheduler (re-add with new cron)."""
        # Remove and re-add to update trigger
        await self.remove_job(job.id)
        if job.enabled:
            return await self.add_job(job)
        return True

    async def remove_job(self, job_id: str) -> bool:
        """Remove a job from the scheduler."""
        if not self.scheduler:
            return False

        try:
            self.scheduler.remove_job(job_id)
            self._job_id_map.pop(job_id, None)
            logger.debug(f"Removed job {job_id} from scheduler")
            return True
        except Exception:
            # Job might not exist in scheduler
            return False

    async def _prune_job_history(self, session: AsyncSession, job_id: str, keep: int = 100) -> None:
        """Prune old job runs, keeping only the most recent `keep` entries.

        Called automatically after each job fire to maintain history size.
        """
        from sqlalchemy import delete, select

        from .db.models import JobRun

        try:
            # Get IDs of runs to delete (all but the most recent `keep`)
            subq = (
                select(JobRun.id)
                .where(JobRun.job_id == job_id)
                .order_by(JobRun.fired_at.desc())
                .offset(keep)
                .subquery()
            )
            delete_stmt = delete(JobRun).where(JobRun.id.in_(select(subq.c.id)))
            result = await session.execute(delete_stmt)
            if result.rowcount:
                logger.debug(f"Pruned {result.rowcount} old runs for job {job_id}")
        except Exception as e:
            # Log but don't fail the job fire if pruning fails
            logger.warning(f"Failed to prune job history for {job_id}: {e}")

    async def _fire_job_by_id(self, job_id: str) -> None:
        """Fire a job by ID (lookup from DB).

        One firing of a job at a time (`flow_advance`): a flow asks for its firing when its work
        moves, as well as at its tick, and two firings deciding at once could both stage the same
        task. Serialised, each reads what the one before it committed -- the idempotence every
        tick already relies on. The job is read inside the lock, so a waiting firing acts on the
        row as it stands when it runs.
        """
        lock = self._fire_locks.setdefault(job_id, asyncio.Lock())
        async with lock, async_session_factory() as session:
            job = await session.get(AIJob, job_id)
            if job and job.enabled:
                await self._fire_job_internal(job, trigger="scheduled", session=session)

    async def _fire_job_internal(
        self,
        job: AIJob,
        trigger: str = "scheduled",
        session: Optional[AsyncSession] = None,
    ) -> bool:
        """Fire a job through the Hub's direct execution path (task 3.10).

        Delegates to `_do_fire_job`, which spawns the agent directly — no synthetic
        `Message` for the watchdog to detect and re-trigger.
        """
        attributes = {"aw.job.id": job.id, "aw.job.name": job.name, "aw.job.trigger": trigger}
        async with traces.work("job", job.project_id, **attributes):
            # If session provided, use it; otherwise create our own
            if session is not None:
                return await self._do_fire_job(job, trigger, session)

            async with async_session_factory() as new_session:
                return await self._do_fire_job(job, trigger, new_session)

    async def _do_fire_job(
        self,
        job: AIJob,
        trigger: str,
        session: AsyncSession,
    ) -> bool:
        """Fire *job* through the Hub's direct execution path (task 3.10).

        No synthetic `Message`, no watchdog message-scanning round trip — the outcome
        (fired, skipped, or a concrete failure reason) is known synchronously, unlike the
        old message-based protocol, which could only ever record "fired" and never learned
        whether the watchdog actually managed to trigger anything.
        """
        from .inbound_queue import new_entry
        from .turn_scheduler import no_turn_began, schedule_accepted

        # Bound before anything that can raise: the handler below reads both, and an exception
        # ahead of their old binding points raised `UnboundLocalError` out of it (D2a).
        pending_edit_payload: Optional[dict] = None
        acting_agent = job.agent
        # F349, design D6: set once the entry's commit lands. From there the firing is work whose
        # entry is queued and will run, so a later raise is not a failed firing.
        accepted = False
        turn_began = True
        try:
            fired_at = datetime.now(timezone.utc)

            # `job.last_run`/`job.run_count` are NOT stamped here (finding F11). Every skip branch
            # below returns after this point, so a counter incremented here would describe "the
            # scheduler considered this job", not "this job ran" — measured on 2026-08-23 as
            # `run_count` 9 for 4 firings that actually spawned an agent, with `last_run` pointing
            # at a skip. Both are stamped once, further down, at the same point `run.status`
            # becomes `in_progress`: the firing reached a queued entry. `next_run` below is
            # different and stays here — the schedule advances whether or not the firing did work,
            # and a `next_run` left in the past would be its own lie.

            # Recompute next run
            try:
                from croniter import croniter

                itr = croniter(job.cron, fired_at)
                job.next_run = itr.get_next(datetime)
            except Exception:
                job.next_run = None

            # Loaded before the resume lookup and before the `JobRun` exists, because the busy guard
            # below must be able to return without writing one at all (design D4, task 1.4) and it
            # only applies to loops.
            loop_result = await session.execute(select(Loop).where(Loop.job_id == job.id))
            loop = loop_result.scalars().first()
            if loop is not None:
                # A loop's firing is its tick; a flow is a loop on a spec document.
                traces.annotate(
                    kind="loop_tick",
                    **{"aw.loop.id": loop.id, "aw.spec.document.id": loop.spec_document_id},
                )
                # D2a: a staged edit is applied *before* the guard when no firing of this job is
                # active, so the guard, the skip check and `decide_firing` all ask about the agent
                # that will run. An operator who switches away from a held agent would otherwise
                # be refused on that agent's hold every tick. Its emit follows each return below.
                pending_edit_payload = await _apply_staged_edit_if_idle(session, loop, job)
                acting_agent = job.agent
                # A build's loop asks its build first (`a-build-has-a-driver-a-level-and-its-
                # people`, D6/D7): its window and its cap, and a lead-driven build's firing briefs
                # its lead instead of selecting work. Records no `JobRun`, as the busy guard does.
                if await self._build_firing(session, job, loop):
                    if pending_edit_payload is not None:
                        await _emit_loop_edit_applied(session, pending_edit_payload)
                        pending_edit_payload = None
                    return False

            resume_session_id = job.last_session_id if job.session_mode == "resume" else None
            conversation = None
            if resume_session_id:
                conversation = await conversation_for_provider_session(
                    session,
                    project_id=job.project_id,
                    agent=job.agent,
                    provider_session_id=resume_session_id,
                )
            if loop is not None:
                # `_loop_flow_busy_reason`, not `_loop_agent_busy_reason`: refusing the whole
                # firing because *the job's* agent is mid-turn is right for a loop and wrong for a
                # flow, where another agent may be free for independent work (design D12). The
                # narrower question — busy *and* nobody else could be staffed, because nobody is
                # free or the queue holds nothing to give them — is identical for every
                # single-agent loop, so this branch behaves exactly as it did for all of them.
                busy_reason = await _loop_flow_busy_reason(session, loop, job.agent)
                if busy_reason:
                    # **Records nothing.** No `JobRun`, and no event either: the agent's own
                    # running `Run` already carries the fact that it is working, and
                    # `_batch_loop_summaries` reads exactly that row to report the loop as firing.
                    # A row here would duplicate it and, at a five-minute tick, evict real history
                    # through `_prune_job_history`'s 100-row window -- which is the problem this
                    # guard exists to prevent, reintroduced by its own bookkeeping.
                    #
                    # The commit is still needed: `job.next_run` was advanced above, and a refused
                    # firing that left it in the past would be its own lie. Nothing else is dirty
                    # at this point, so this persists the schedule and no more.
                    await session.commit()
                    if pending_edit_payload is not None:
                        await _emit_loop_edit_applied(session, pending_edit_payload)
                        pending_edit_payload = None
                    logger.debug(f"Job {job.id} fire refused: {busy_reason}")
                    return False

            if loop is None:
                # F925: before the run, entry and conversation exist, so the refusal leaves none.
                unfirable = await agent_unfirable_reason(session, job.project_id, job.agent)
                if unfirable:
                    raise _AgentNotFirableError(unfirable)

            # Create run record
            run_id = f"run-{short_id()}"
            run = JobRun(
                id=run_id,
                job_id=job.id,
                project_id=job.project_id,
                fired_at=fired_at,
                status="fired",
                trigger=trigger,
                session_id=resume_session_id,
                conversation_id=conversation.id if conversation is not None else None,
            )
            session.add(run)

            # Prune old history (keep last 100 runs per job)
            await self._prune_job_history(session, job.id)

            if loop is None:
                # A plain job's message is a standing instruction (`_loop_agent_busy_reason`), and
                # one queued copy keeps it (`a-spent-allowance-holds-the-queue`, D7). Queuing a copy
                # per tick would not: a job that does not resume gets a conversation per firing,
                # so at the reset they would be delivered as separate turns, back to back, into
                # the allowance that has just come back.
                coalesce_reason = await _held_job_coalesce_reason(session, job, run_id)
                if coalesce_reason:
                    # Counted in place, as a continuing loop stall is (D6 of
                    # `loop-notices-and-reacts`): the first coalesced firing writes a row and the
                    # next ones count against it.
                    counted = await _stall_run_to_increment(
                        session, job.id, coalesce_reason, exclude_run_id=run_id
                    )
                    if counted is not None:
                        counted.tick_count += 1
                        await _discard_unused_run(session, run)
                        await session.commit()
                        logger.debug(
                            f"Job {job.id} coalesced ({counted.tick_count}): {coalesce_reason}"
                        )
                        return False
                    run.status = "skipped"
                    run.error_summary = coalesce_reason
                    await session.commit()
                    await persist_event(
                        session,
                        job.project_id,
                        "job_run_skipped",
                        {
                            "job_id": job.id,
                            "job_name": job.name,
                            "agent": job.agent,
                            "trigger": trigger,
                            "job_run_id": run_id,
                            "reason": coalesce_reason,
                        },
                        agent=job.agent,
                    )
                    logger.info(f"Job {job.id} fire coalesced: {coalesce_reason}")
                    return False

            # Design D11 (task A2.2): stage-apply any pending edit in memory before the stop check
            # below and before the briefing is composed further down — both must see this loop's
            # current definition, not one still waiting on the firing after next. The audit event
            # is emitted only after this branch's own commit lands `run`'s final status (below),
            # not here — see `_stage_pending_loop_edit`'s own comment for why.
            if loop is not None and pending_edit_payload is None:
                pending_edit_payload = await _stage_and_release_loop_edit(
                    session,
                    loop,
                    job,
                    agent_archived=bool(loop.pending_agent)
                    and await _agent_archived(session, job.project_id, loop.pending_agent),
                )

            loop_stop_reason = await _loop_stop_reason(session, job)
            if loop_stop_reason:
                run.status = "skipped"
                run.error_summary = loop_stop_reason
                # D17/B2.5. One statement of what ending means, shared with the operator's own
                # stop in `api/v1/jobs.py` — which used to keep a partial copy of this and left
                # out the two halves that matter most, `stopped_at` and disabling the job.
                end_loop(
                    job,
                    loop,
                    reason=loop_stop_reason,
                    when=fired_at,
                    completed=loop_stop_reason == QUEUE_DRAINED_REASON,
                )
                await session.commit()
                if pending_edit_payload is not None:
                    await _emit_loop_edit_applied(session, pending_edit_payload)
                    pending_edit_payload = None
                await persist_event(
                    session,
                    job.project_id,
                    "job_run_skipped",
                    {
                        "job_id": job.id,
                        "job_name": job.name,
                        "agent": job.agent,
                        "trigger": trigger,
                        "job_run_id": run_id,
                        "reason": loop_stop_reason,
                    },
                    agent=job.agent,
                )
                loop_stopped_payload = {
                    "job_id": job.id,
                    "loop_id": loop.id if loop is not None else None,
                    "reason": loop_stop_reason,
                }
                await persist_event(
                    session,
                    job.project_id,
                    "loop_stopped",
                    loop_stopped_payload,
                    agent=job.agent,
                    loop_id=loop.id if loop is not None else None,
                )
                await sse_manager.broadcast(job.project_id, "loop_stopped", loop_stopped_payload)
                if loop is not None and loop_stop_reason == QUEUE_DRAINED_REASON:
                    # A second, independent event (design D6) — "the queue is empty" and "was a
                    # request in flight when it emptied" are two facts a reader should not have to
                    # parse out of one payload. `loop_stopped` above is unchanged by this branch.
                    pending_request = await _pending_loop_request(
                        session, job, loop, exclude_run_id=run_id
                    )
                    loop_queue_exhausted_payload = {
                        "job_id": job.id,
                        "loop_id": loop.id,
                        "pending_request": pending_request,
                    }
                    await persist_event(
                        session,
                        job.project_id,
                        "loop_queue_exhausted",
                        loop_queue_exhausted_payload,
                        agent=job.agent,
                        loop_id=loop.id,
                    )
                    await sse_manager.broadcast(
                        job.project_id, "loop_queue_exhausted", loop_queue_exhausted_payload
                    )
                # Remove from the live scheduler so it does not fire again next cron tick only to be
                # skipped again — the same call `remove_job` already makes for a job an operator
                # disables by hand.
                await self.remove_job(job.id)
                logger.info(f"Job {job.id} loop stopped: {loop_stop_reason}")
                return False

            content = job.message
            pack: Optional[context_pack.Pack] = None
            # Who this firing is actually for. `job.agent` until a selection says otherwise
            # (design D2) — a job with no loop has no selection to say anything, so it stays the
            # job's own agent and this variable changes nothing for it.
            acting_agent = job.agent
            # Bound before the branch because the queue entry below reads it, and that line is
            # outside it: a plain scheduled job has no loop, makes no selection, and must reach
            # `new_entry` with `review_task_id=None` rather than a `NameError`.
            selection: Optional[LoopSelection] = None
            extra_selections: "list[LoopSelection]" = []
            if loop is not None:
                # Set-valued as of `loop-becomes-a-flow` group 1, and carrying its own agent as
                # of group 2 (design D2). Still at most one member until group 5 widens it, so the
                # firing keeps its single-selection shape and unwraps at this boundary.
                # One decision, one walk (design D3). This used to claim, find nothing, and then
                # walk the whole dependency gate a *second* time inside `_loop_stall_reason` just
                # to produce the sentence explaining why — on exactly the firings doing no work.
                decision = await decide_firing(session, loop, default_agent=job.agent)
                # Design D4 rung 3, and rung 1b. Emitted before anything else this firing does,
                # including before a refusal returns below: a review nobody can take is a fact
                # about the queue that outlives this tick, and the operator is the only one who
                # can resolve it. Never disables the job -- same reasoning that chose *skip* over
                # *stop* on 2026-08-20, since `remove_job` is not undone by resolving anything.
                for unstaffed_task_id, unstaffed_reason in decision.unstaffed:
                    await _emit_review_unstaffed(
                        session, job, loop, unstaffed_task_id, unstaffed_reason
                    )
                    # A turn or review nobody can take is a stall (`stalls.py`); the same one on
                    # every tick is one stall, counted.
                    stalls.report(
                        job.project_id,
                        cause=stalls.classify_unstaffed(unstaffed_reason),
                        subject=unstaffed_task_id,
                        text=unstaffed_reason,
                        task_id=unstaffed_task_id,
                        loop_id=loop.id,
                    )
                for deferred_task_id, deferred_reason in decision.deferred:
                    # Design D6. Logged, never surfaced -- a flow with more ready work than agents
                    # defers on every tick by design, and an event for that would bury
                    # `review_unstaffed` under the healthy case. See `FiringDecision.deferred`.
                    logger.debug(f"Job {job.id} deferred {deferred_task_id}: {deferred_reason}")
                if decision.checks_waits:
                    # What the decision could not do itself, since it writes nothing (D6): a run
                    # where none is current, and the return of work its own failure failed (D7's
                    # backstop, for a run that decided while its task could not yet be returned).
                    from . import project_checks

                    for waiting_task_id, wait in decision.checks_waits:
                        if wait.needs_a_run:
                            project_checks.schedule(job.project_id, waiting_task_id)
                        elif wait.returns_the_work:
                            project_checks.schedule_return(waiting_task_id)
                if decision.approvals:
                    # A flow-driven Fast build's finished work, its checks passed: approved by the
                    # flow, as the operator's job, with no review staged (slice D, D4).
                    await _approve_at_fast(session, job, loop, decision.approvals)
                # The firing's own selection is the first; `extra_selections` are staged after this
                # one is fully away, each with its own `JobRun` and conversation (design D13). The
                # split keeps every path below -- stall, skip, resume, briefing -- exactly the shape
                # it had when at most one selection existed.
                if decision.kind == DECISION_IN_FLIGHT:
                    # Finding F23. Every candidate is being worked right now, so there is nothing
                    # for this firing to start and nothing wrong to report. **Records nothing** --
                    # the same reasoning `_loop_flow_busy_reason` gives for the whole-firing case:
                    # the agents' own running rows already carry the fact that they are working, and
                    # a row here would duplicate it and evict real history through
                    # `_prune_job_history`'s window at a five-minute cadence.
                    await _discard_unused_run(session, run)
                    await session.commit()
                    if pending_edit_payload is not None:
                        await _emit_loop_edit_applied(session, pending_edit_payload)
                        pending_edit_payload = None
                    logger.debug(
                        f"Job {job.id} firing skipped: "
                        f"{len(decision._cannot_staff)} task(s) already in flight"
                    )
                    return False
                selection = decision.selections[0] if decision.selections else None
                extra_selections = list(decision.selections[1:])
                claimed_task = selection.task if selection is not None else None
                if claimed_task is None:
                    stall_reason = decision.stall_reason
                    if stall_reason:
                        # Skipped, not stopped: the job stays enabled and stays in the live
                        # scheduler, so the next tick picks the queue up the moment something
                        # becomes claimable again. See `_loop_stall_reason` for why this is not
                        # the `_loop_stop_reason` branch above.
                        #
                        # Design D6: a *continuing* stall counts in place rather than appending.
                        # The row this firing built is discarded in that case, so twenty refusals
                        # leave one row reading 20 instead of twenty rows reading the same thing.
                        counted = await _stall_run_to_increment(
                            session, job.id, stall_reason, exclude_run_id=run_id
                        )
                        if counted is not None:
                            counted.tick_count += 1
                            # `fired_at` is deliberately not moved. Kept at the first refusal, the
                            # row reads "this stall began then and has been re-checked N times",
                            # and genuine firings that happen later sort above it in a history view
                            # ordered by `fired_at`. Moving it would send a stalled loop's row back
                            # to the top of that list every five minutes — the same burying this
                            # decision exists to stop, by another route.
                            await _discard_unused_run(session, run)
                            await session.commit()
                            if pending_edit_payload is not None:
                                await _emit_loop_edit_applied(session, pending_edit_payload)
                                pending_edit_payload = None
                            logger.debug(
                                f"Job {job.id} stall continues "
                                f"({counted.tick_count}): {stall_reason}"
                            )
                            return False
                        run.status = "skipped"
                        run.error_summary = stall_reason
                        await session.commit()
                        if not decision.unstaffed:
                            # Nothing claimable for a reason no task names (the unstaffed ones
                            # were reported above, each under its task).
                            stalls.report(
                                job.project_id,
                                cause="loop_stalled",
                                subject=loop.id,
                                text=stall_reason,
                                loop_id=loop.id,
                            )
                        if pending_edit_payload is not None:
                            await _emit_loop_edit_applied(session, pending_edit_payload)
                            pending_edit_payload = None
                        await persist_event(
                            session,
                            job.project_id,
                            "job_run_skipped",
                            {
                                "job_id": job.id,
                                "job_name": job.name,
                                "agent": job.agent,
                                "trigger": trigger,
                                "job_run_id": run_id,
                                "reason": stall_reason,
                            },
                            agent=job.agent,
                            loop_id=loop.id,
                        )
                        logger.info(f"Job {job.id} fire skipped: {stall_reason}")
                        return False
                # F925: the agent this firing is for, asked before it enters a task or queues
                # anything. The row built above is dropped, so a loop that fails this way every
                # tick counts into one `failed` row (the crash path) instead of writing one each.
                unfirable = await agent_unfirable_reason(
                    session, job.project_id, selection.agent if selection is not None else job.agent
                )
                if unfirable:
                    await _discard_unused_run(session, run)
                    raise _AgentNotFirableError(unfirable)
                if claimed_task is not None and not selection.is_review:
                    # Entering the task is `enter_selected_task`'s single statement, shared with
                    # `_stage_selection` (finding F45): `pending -> assigned` for ordinary work and
                    # the assignee. **Never a review** (D1 of
                    # `a-flow-stages-its-review-in-the-dispatch`, F327): staging one here committed
                    # it before the dispatch, so a dispatch refused afterwards left the reviewer
                    # named on a review that never ran. The queued entry's `review_task_id` makes
                    # the dispatch stage it under its own rollback instead.
                    #
                    # From group 5 the assignee write is a no-op for a resumption rather than an
                    # overwrite: `decide_firing` resolves an already-assigned task to its own
                    # assignee (design D12 step 1), so the value written back is the one already
                    # there. It used to be `default_agent` unconditionally, which under width
                    # silently reassigned another agent's running task to the job's own.
                    await enter_selected_task(
                        session,
                        claimed_task,
                        agent=selection.agent,
                        is_review=selection.is_review,
                        origin=ORIGIN_JOB,
                        job_id=job.id,
                    )
                # `selection` is None on the "never filled" queue — no task, but the firing still
                # proceeds, because filling the queue is the agent's job (`_loop_stall_reason`).
                # That firing is for the job's own agent, which `acting_agent` already holds.
                if selection is not None and selection.agent != job.agent:
                    acting_agent = selection.agent
                    # A conversation found above was looked up for *the job's* agent, before this
                    # firing knew who it was for. Reusing it would put one agent's turn in another
                    # agent's thread. A fresh conversation for the acting agent is the only
                    # correct answer here; resuming a provider session across a change of agent is
                    # not a thing this product does.
                    #
                    # The deeper fix is ordering: the resume lookup runs before the claim and
                    # takes `job.agent`, so it answers about the wrong agent whenever a selection
                    # diverges. Restructuring that region is
                    # `loop-notices-and-reacts`' firing-decision work, not this group's — until
                    # then this guard keeps the divergence from producing a wrong thread.
                    conversation = None
                    resume_session_id = None
                prior_checkpoint = await _briefing_checkpoint(
                    session,
                    loop,
                    claimed_task,
                    # `selection` is None on the "never filled" queue, where there is no task and
                    # so nothing to be reviewing.
                    is_review=bool(selection is not None and selection.is_review),
                )
                # Chosen before the entry exists and recorded against it below, in its
                # transaction (`each-task-s-briefing-carries-the-few-items-that-matter`, D2).
                pack = await context_pack.for_briefing(
                    session,
                    claimed_task,
                    is_review=bool(selection is not None and selection.is_review),
                )
                briefing = await _compose_loop_briefing(
                    session,
                    loop,
                    claimed_task,
                    prior_checkpoint,
                    is_review=bool(selection is not None and selection.is_review),
                    agent=acting_agent,
                    pack=pack,
                )
                content = f"{briefing}\n{job.message}"

            if conversation is None and selection is not None:
                # Work sent back is redone in the thread it was done in (FR-15).
                conversation = await _sent_back_thread(session, selection)
            # Refused firings leave no conversation implying work happened. Resume lookup stays
            # above the refusal points so an existing conversation is still reused, but a new row
            # is created only once the firing is known to proceed.
            if conversation is None:
                conversation = new_conversation(
                    project_id=job.project_id, agent=acting_agent, origin="job"
                )
                if resume_session_id:
                    # A job's stored last_session_id: nothing recorded which CLI made it.
                    set_provider_session(conversation, resume_session_id, None)
                session.add(conversation)
                await inherit_runtime_overrides(session, conversation)
            # Named from the job, not its message: a schedule fires the same message repeatedly,
            # and the job's name is what the operator recognises the thread by. A loop's task
            # turn also says whose turn and which kind (F61).
            title_task = selection.task if selection is not None else None
            title_review = bool(selection is not None and selection.is_review)
            name_conversation(
                conversation,
                # From `selection`, not `claimed_task`: `selection` is bound for a plain job too.
                job_conversation_title(
                    job.name,
                    acting_agent,
                    title_task,
                    title_review,
                    (
                        (await earlier_turns_on_task(session, title_task.id, title_review)) + 1
                        if title_task is not None
                        else 1
                    ),
                ),
            )
            run.conversation_id = conversation.id

            entry = new_entry(
                project_id=job.project_id,
                agent=acting_agent,
                origin_type="job",
                content=content,
                hop_depth=0,
                job_id=job.id,
                session_mode=job.session_mode,
                session_id=resume_session_id,
                conversation_id=conversation.id,
                # Design D9, and the whole of task 4b. Without this the reviewer is fired into its
                # own working checkout, where the author's unmerged work does not exist -- finding
                # F10 reproduced by the flow that was meant to make review routine. Set only for a
                # selection the ladder made *as a review*, so ordinary work acquires no checkout.
                review_task_id=(
                    selection.task.id if (selection is not None and selection.is_review) else None
                ),
                # `every-run-knows-its-task` D1/D2: the other half of the same selection, set only
                # where the ladder made this an ordinary claim. Never both on one entry — a firing
                # is either reviewing or working, and the field that isn't its kind stays `None`
                # (design D3 depends on this: it is what lets the scheduler tell the two apart).
                task_id=(
                    selection.task.id
                    if (selection is not None and not selection.is_review)
                    else None
                ),
            )
            session.add(entry)
            if pack is not None and claimed_task is not None:
                await context_pack.record(
                    session,
                    job.project_id,
                    entry.id,
                    claimed_task.id,
                    context_pack.role_of(bool(selection is not None and selection.is_review)),
                    pack,
                )
            # The firing genuinely becomes "in progress" here, not at `JobRun` creation above —
            # `status="fired"` there only means "successfully enqueued"; every early-return
            # above this point (skip, loop-stopped) overwrites it with `"skipped"` first, so
            # only a firing that actually reaches a queued entry ever becomes "in_progress"
            # (design D13, task A4.3). `finalize_job_run_for_conversation` flips it to a
            # terminal status once the agent's own `Run` ends (`agent_trigger.py`).
            run.status = "in_progress"
            # F11: the job's own counters are stamped at exactly this boundary, for exactly the
            # reason the paragraph above gives for `in_progress` — this is where a firing stops
            # being a consideration and becomes work. A `schedule_agent` failure below still
            # counts: the entry is queued and the job did fire; only the turn did not start.
            job.last_run = fired_at
            job.run_count += 1
            await session.commit()
            accepted = True
            job_id, project_id, job_name = job.id, job.project_id, job.name
            entry_id, conversation_id = entry.id, conversation.id

            # Phase 1 of design D5's width: every extra selection's rows are written **before any
            # turn starts**, including this firing's own. `loop` is not None whenever the list is
            # non-empty — only `decide_firing` produces selections and only a loop reaches it.
            staged_extras: "list[tuple[str, str]]" = []
            if extra_selections:
                assert loop is not None
                staged_extras = await self._stage_additional_selections(
                    job, loop, extra_selections, trigger, fired_at
                )

            if pending_edit_payload is not None:
                await _emit_loop_edit_applied(session, pending_edit_payload, accepted=True)
                pending_edit_payload = None

            # Every event below is about a committed entry, so each is written in its own session
            # and never raises (F349, design D6): a failed event write used to skip the start and
            # record a queued firing as failed.
            queue_payload = {
                "entry_id": entry_id,
                "agent": acting_agent,
                "origin_type": "job",
                "hop_depth": 0,
                "job_id": job_id,
                "conversation_id": conversation_id,
            }
            await persist_accepted_event(
                project_id, "queue_entry_queued", queue_payload, agent=acting_agent
            )
            await sse_manager.broadcast(project_id, "queue_entry_queued", queue_payload)
            # Never raises. A transient failure is retried by the Hub and comes back as a
            # non-terminal wait, which leaves the `JobRun` in progress: a firing that has not
            # started yet, not a failed one.
            schedule_result = await _outcome_for_conversation(
                project_id, await schedule_accepted(project_id, acting_agent), conversation_id
            )
            turn_began = not no_turn_began(schedule_result)
            if not turn_began:
                # This is the same terminal outcome startup reconciliation would eventually
                # record, reached honestly at the moment the Hub knows no turn began. Reusing
                # `failed` also keeps JobCard's existing error-summary presentation.
                run.status = "failed"
                run.error_summary = schedule_result.waiting_reason
                await session.commit()

            await sse_manager.broadcast(
                project_id,
                "job_fired",
                {
                    "id": job_id,
                    "name": job_name,
                    "agent": acting_agent,
                    "trigger": trigger,
                    "job_run_id": run_id,
                },
            )

            await persist_accepted_event(
                project_id,
                "job_fired",
                {
                    "job_id": job_id,
                    "job_name": job_name,
                    "agent": acting_agent,
                    "trigger": trigger,
                    "job_run_id": run_id,
                },
                agent=acting_agent,
            )

            # Phase 2 of design D5's width: every extra selection's rows exist by now, so this
            # only starts their turns. See `_stage_additional_selections` for why the two are
            # separated.
            await self._start_additional_turns(project_id, staged_extras)

            logger.info(f"Job {job_id} fired (trigger: {trigger})")
            # The row above already says `failed`; the answer agrees with it (F412), so a press
            # is told no turn began instead of `200 {"success": true}`. The firing's events and
            # extra selections above are still owed, which is why this is the last line.
            return turn_began

        except Exception as e:
            error_summary = _safe_error_summary(e)
            if accepted:
                # F349, design D6: the entry is committed and queued, and `run` already says what
                # is true of it. Recording `failed` here would be the lie; the session may be
                # mid-failure, so it is rolled back and nothing more is written on it.
                await session.rollback()
                logger.error(f"Job {job_id} fired, then failed after queueing: {error_summary}")
                return turn_began
            logger.error(f"Failed to fire job {job.id}: {error_summary}")
            # Finding F413: every failed firing leaves a `failed` row. Where this firing has no row
            # in the session -- it raised before building one, or after discarding it as a
            # decline -- one is built here. Without it nothing was written, the event (if any)
            # named a row that did not exist, and a press could not tell the crash from a healthy
            # decline that also writes nothing: it re-decided the loop and answered "nothing is
            # wrong". On the cron path the crash existed only in this log line.
            failed_run = run if "run" in locals() and run in session else None
            if failed_run is None:
                # A crash that recurs every tick counts into its row, as a continuing stall does,
                # rather than evicting real history through `_prune_job_history`'s window. A press
                # reads the count as its answer (`run_job`'s `counted`).
                counted = await _stall_run_to_increment(
                    session, job.id, error_summary, exclude_run_id=None, status="failed"
                )
                if counted is not None:
                    counted.tick_count += 1
                    await session.commit()
                    await self._announce_edit_after_failure(session, pending_edit_payload)
                    return False
                failed_run = JobRun(
                    id=f"run-{short_id()}",
                    job_id=job.id,
                    project_id=job.project_id,
                    fired_at=datetime.now(timezone.utc),
                    status="failed",
                    trigger=trigger,
                    session_id=job.last_session_id if job.session_mode == "resume" else None,
                )
                session.add(failed_run)
                await self._prune_job_history(session, job.id)
            failed_run.status = "failed"
            failed_run.error_summary = error_summary
            await persist_event(
                session,
                job.project_id,
                "job_run_failed",
                {
                    "job_id": job.id,
                    "job_name": job.name,
                    "agent": acting_agent,
                    "trigger": trigger,
                    "job_run_id": failed_run.id,
                    "error_summary": error_summary,
                },
                agent=acting_agent,
                severity="error",
            )
            await session.commit()
            await self._announce_edit_after_failure(session, pending_edit_payload)
            return False

    async def _build_firing(self, session: AsyncSession, job: AIJob, loop: Loop) -> bool:
        """What a build's loop does before anything else, or `False` for a loop no build owns (and
        for a flow-driven build free to hand out work, whose firing then proceeds as any flow's).

        * Outside its window, or over its cap, nothing new is handed out and running turns are left
          alone: before the window opens the firing just waits; once it has closed, or the cap is
          reached, the build stops with the reason, its job is paused and the operator is told.
          Raising the cap or moving the window resumes it (`PATCH /builds/{id}`).
        * A lead-driven build's firing selects no work: it queues one brief to the lead, unless the
          previous one is still unread.

        Returns `True` when the firing is done (it committed what it changed).
        """
        from . import builds
        from .db.models import Build, SpecDocument
        from .turn_scheduler import schedule_accepted

        build = (
            (await session.execute(select(Build).where(Build.loop_id == loop.id))).scalars().first()
        )
        if build is None:
            return False
        # Each firing evaluates the build against done meaning landed (`work-is-done-when-it-has-
        # landed-on-master-not-when-it-is-approved`): one finished before that rule, with approved
        # work not landed yet, runs again (FR-8); a running one whose last work landed finishes.
        if not await builds.reopen_if_unfinished(session, build):
            await builds.finish_build_if_done(session, build)
        if build.state == builds.FINISHED:
            if await builds.loop_has_open_work(session, build):
                # The build is done and its queue is not: a fix task the Hub filed carries the
                # loop and no build, and the flow works it as any flow does (F1113). The cap and
                # window still bound it, by waiting: stopping would mark a finished build as
                # stopped, and nothing about it is left to resume.
                verdict = await builds.may_hand_out(session, build, builds.now())
                if verdict.allowed:
                    return False
                await session.commit()
                logger.info(
                    f"Finished build {build.id}'s queue waits: "
                    f"{verdict.stop_reason or verdict.wait_reason}"
                )
                return True
            # A stop condition that holds ends it on the firing's ordinary path, which records why,
            # so a press of Run is answered rather than read as a failure.
            if await _loop_stop_reason(session, job):
                return False
            # Every task closed: the loop ends as a drained queue's does, once (the end of a finish
            # whose queue still held work, or one recorded before its loop could be ended).
            await builds.end_loop_of(session, build)
            await session.commit()
            await self.remove_job(job.id)
            return True
        if build.state != builds.RUNNING:
            await session.commit()
            return True
        if await _loop_stop_reason(session, job):
            # The loop's own stop conditions (its stop time, a drained queue) are the firing's
            # ordinary path, which ends it; a build's window and cap are asked only of a live loop.
            return False
        verdict = await builds.may_hand_out(session, build, builds.now())
        if not verdict.allowed:
            if verdict.stop_reason:
                await builds.stop(session, build, verdict.stop_reason)
                await session.commit()
                await builds.notify_stopped(session, build, verdict.stop_reason)
                await self.remove_job(job.id)
                logger.info(f"Build {build.id} stopped: {verdict.stop_reason}")
            else:
                await session.commit()
                logger.debug(f"Build {build.id} waits: {verdict.wait_reason}")
            return True
        if build.driver != builds.DRIVER_LEAD:
            return False
        document = await session.get(SpecDocument, build.document_id)
        title = (document.title or document.path) if document is not None else build.document_id
        entry_id = await builds.queue_brief(session, build, title, job.id)
        lead = build.lead
        await session.commit()
        if entry_id is not None and lead:
            await schedule_accepted(job.project_id, lead)
        return True

    async def _announce_edit_after_failure(
        self, session: AsyncSession, pending_edit_payload: Optional[dict]
    ) -> None:
        """Announce a staged edit the failure's commit landed, without letting the announcement
        raise out of the failure path: the raise being handled may have been this very emit
        (F413's discarded-row case), and the failed row is already committed."""
        if pending_edit_payload is None:
            return
        try:
            await _emit_loop_edit_applied(session, pending_edit_payload)
        except Exception as e:
            logger.error(f"Loop edit audit failed after a failed firing: {_safe_error_summary(e)}")

    async def _stage_additional_selections(
        self,
        job: AIJob,
        loop: Loop,
        selections: "list[LoopSelection]",
        trigger: str,
        fired_at: datetime,
    ) -> "list[tuple[str, str]]":
        """Write every extra selection's rows, and start none of their turns. Returns
        `(agent, run_id)` for each one that staged.

        **The split between staging and starting is a correctness requirement, found by task 10.6
        on 2026-08-24.** The first version staged each extra selection *and* started its turn, in a
        loop that ran after the primary selection's turn was already away. A turn that ends calls
        `finalize_job_run_for_conversation`, which writes `job_runs` — so with a fast turn (a test's
        fake pty, or any quick real one) the primary's completion interleaved with the staging of
        the third selection and produced
        `StaleDataError: UPDATE statement on table 'job_runs' expected to update 1 row(s); 0 were
        matched`. The third selection was then dropped, silently, and the firing did less than it
        had decided to.

        Every row this firing writes is therefore written before any turn is started, and the only
        thing left to interleave with a completing turn is `schedule_agent`, which takes the
        per-agent lock and is built for exactly that.

        A selection that fails to stage is logged and skipped; the others still go. Each stands or
        falls alone, which is the same independence design D13 gives them a `JobRun` each for.
        """
        staged: "list[tuple[str, str]]" = []
        for selection in selections:
            try:
                run_id = await self._fire_additional_selection(
                    job_id=job.id,
                    loop_id=loop.id,
                    task_id=selection.task.id,
                    agent=selection.agent,
                    is_review=selection.is_review,
                    trigger=trigger,
                    fired_at=fired_at,
                )
            except Exception as error:
                # Contained rather than raised: the outer handler marks *the firing's own* run as
                # failed, and by this point that run is queued and about to start, so letting this
                # escape would record a lie about the one selection that succeeded.
                logger.error(
                    f"Job {job.id} could not stage {selection.agent} for {selection.task.id}: "
                    f"{_safe_error_summary(error)}"
                )
                continue
            if run_id is not None:
                staged.append((selection.agent, run_id))
        return staged

    async def _start_additional_turns(
        self, project_id: str, staged: "list[tuple[str, str]]"
    ) -> None:
        """Start the turns for selections `_stage_additional_selections` already wrote rows for.

        A terminal refusal is recorded against that selection's own `JobRun`, in its own session —
        the same outcome the primary path records for itself, and the reason design D13 gives each
        selection a row: one agent's launch failing says nothing about the others.
        """
        from .turn_scheduler import no_turn_began, schedule_accepted

        for agent, run_id in staged:
            async with async_session_factory() as session:
                run = await session.get(JobRun, run_id)
                conversation_id = run.conversation_id if run is not None else None
            # Never raises; a transient failure is retried by the Hub and leaves the selection's
            # `JobRun` in progress (F349, design D6).
            result = await schedule_accepted(project_id, agent)
            if conversation_id is not None:
                result = await _outcome_for_conversation(project_id, result, conversation_id)
            if no_turn_began(result):
                async with async_session_factory() as session:
                    run = await session.get(JobRun, run_id)
                    if run is not None:
                        run.status = "failed"
                        run.error_summary = result.waiting_reason
                        await session.commit()

    async def _fire_additional_selection(
        self,
        *,
        job_id: str,
        loop_id: str,
        task_id: str,
        agent: str,
        is_review: bool,
        trigger: str,
        fired_at: datetime,
    ) -> "Optional[str]":
        """Stage one more of a wide firing's selections: its own `JobRun`, conversation and queue
        entry, then start its turn (`loop-becomes-a-flow` group 5).

        **Opens its own session, and takes ids rather than ORM objects, and that is a correctness
        requirement rather than a style choice** (found by task 10.6, 2026-08-24). By the time this
        runs, `schedule_agent` has already started the *primary* selection's turn in the background,
        and that turn writes to the same rows through a session of its own — including the primary
        `Conversation` the caller's session still holds. Committing here through the caller's
        session flushed those stale objects and raised
        `StaleDataError: UPDATE statement on table 'conversations' expected to update 1 row(s); 0
        were matched`, which then poisoned the whole firing with a `PendingRollbackError`. A
        separate session touches only the rows this selection creates, which is also what makes the
        containment in the caller true rather than aspirational.

        **Design D13 is why this creates a `JobRun` rather than sharing the firing's.**
        `finalize_job_run_for_conversation` correlates a run back to the `Run` it started **only**
        through `conversation_id` — there is no foreign key, as `models.py` records — and each
        selection gets its own conversation. One row spanning several would have nothing left to
        correlate with, and would need a new rule for when a row covering three agents stops being
        "in progress". One row each keeps the finalize path untouched and each agent's outcome
        separately visible.

        **Never resumes a provider session**, and `session_id` is `None` on both the run and the
        entry. An extra selection is by construction an agent other than the primary one, so
        `job.last_session_id` belongs to somebody else; resuming one agent's session as another is
        not a thing this product does, and the primary path already refuses it for the same reason
        where its own agent diverges.

        Failure is per selection and not fatal to the firing: `run.status` becomes `failed` with the
        scheduler's own reason, exactly as the primary path records a terminal `schedule_agent`
        refusal, and the remaining selections still go.
        """
        async with async_session_factory() as session:
            job = await session.get(AIJob, job_id)
            loop = await session.get(Loop, loop_id)
            task = await session.get(Task, task_id)
            if job is None or loop is None or task is None:
                # Nothing to stage against. Cannot happen from a firing that just read all three,
                # so this is a guard rather than a case — but it *says so*: an earlier version
                # returned silently and turned a staging failure into a firing that quietly did
                # less than it decided to, which is the one outcome a wide firing must never have.
                logger.error(
                    f"Job {job_id} could not stage {agent} for {task_id}: "
                    f"job={job is not None} loop={loop is not None} task={task is not None}"
                )
                return None
            return await self._stage_selection(
                session,
                job=job,
                loop=loop,
                task=task,
                agent=agent,
                is_review=is_review,
                trigger=trigger,
                fired_at=fired_at,
            )

    async def _stage_selection(
        self,
        session: AsyncSession,
        *,
        job: AIJob,
        loop: Loop,
        task: Task,
        agent: str,
        is_review: bool,
        trigger: str,
        fired_at: datetime,
    ) -> str:
        """The body of `_fire_additional_selection`, given rows already loaded in its own session.

        Writes rows only. The turn is started later, by `_start_additional_turns`, once every
        selection's rows exist — see `_stage_additional_selections` for why that ordering matters.
        Returns the `JobRun` id so the starter can record a refusal against it.
        """
        from .inbound_queue import new_entry

        # Shared with `_do_fire_job`'s primary path (finding F45). A review is staged by its
        # dispatch, not here (D1 of `a-flow-stages-its-review-in-the-dispatch`).
        if not is_review:
            await enter_selected_task(
                session, task, agent=agent, is_review=is_review, origin=ORIGIN_JOB, job_id=job.id
            )

        conversation = None
        if not is_review and task.status == "revision_needed":
            # Work sent back is redone in the thread it was done in (FR-15).
            conversation = await sent_back_task_conversation(
                session, project_id=job.project_id, agent=agent, task_id=task.id
            )
        if conversation is None:
            conversation = new_conversation(project_id=job.project_id, agent=agent, origin="job")
            session.add(conversation)
            await inherit_runtime_overrides(session, conversation)
        turn = await earlier_turns_on_task(session, task.id, is_review) + 1
        name_conversation(
            conversation, job_conversation_title(job.name, agent, task, is_review, turn)
        )

        run_id = f"run-{short_id()}"
        run = JobRun(
            id=run_id,
            job_id=job.id,
            project_id=job.project_id,
            fired_at=fired_at,
            # Straight to `in_progress`: unlike the primary row this one is created only once the
            # firing is known to proceed, so it never passes through the `"fired"` state the skip
            # branches above exist to overwrite.
            status="in_progress",
            trigger=trigger,
            session_id=None,
            conversation_id=conversation.id,
        )
        session.add(run)

        prior_checkpoint = await _briefing_checkpoint(session, loop, task, is_review=is_review)
        pack = await context_pack.for_briefing(session, task, is_review=is_review)
        briefing = await _compose_loop_briefing(
            session, loop, task, prior_checkpoint, is_review=is_review, agent=agent, pack=pack
        )
        entry = new_entry(
            project_id=job.project_id,
            agent=agent,
            origin_type="job",
            content=f"{briefing}\n{job.message}",
            hop_depth=0,
            job_id=job.id,
            session_mode=job.session_mode,
            session_id=None,
            conversation_id=conversation.id,
            # Design D9, same as the primary path: only a selection the ladder made *as a review*
            # gets a checkout of the author's work.
            review_task_id=task.id if is_review else None,
            # `every-run-knows-its-task` D1/D2, same as the primary path: the other half of the
            # same selection, and never both on one entry.
            task_id=task.id if not is_review else None,
        )
        session.add(entry)
        if pack is not None:
            await context_pack.record(
                session, job.project_id, entry.id, task.id, context_pack.role_of(is_review), pack
            )
        # `run_count` is not touched here: it counts firings, not dispatches (design D1,
        # `a-firing-is-counted-once-however-many-agents-it-starts`) — the primary path already
        # stamped it once for this firing, and an additional selection is the same firing reaching
        # a second agent, not a second firing. `job.last_run` is not touched either: the firing has
        # one time, already stamped, and moving it per selection would make it mean "the last agent
        # started".
        await session.commit()

        queue_payload = {
            "entry_id": entry.id,
            "agent": agent,
            "origin_type": "job",
            "hop_depth": 0,
            "job_id": job.id,
            "conversation_id": conversation.id,
        }
        # The rows are committed, so the selection is staged whatever happens to its events
        # (F349, design D6): a raise here used to make the caller skip a queued entry's start.
        await persist_accepted_event(
            job.project_id, "queue_entry_queued", queue_payload, agent=agent
        )
        await sse_manager.broadcast(job.project_id, "queue_entry_queued", queue_payload)

        fired_payload = {
            "job_id": job.id,
            "job_name": job.name,
            "agent": agent,
            "trigger": trigger,
            "job_run_id": run_id,
        }
        await sse_manager.broadcast(
            job.project_id,
            "job_fired",
            {
                "id": job.id,
                "name": job.name,
                "agent": agent,
                "trigger": trigger,
                "job_run_id": run_id,
            },
        )
        await persist_accepted_event(job.project_id, "job_fired", fired_payload, agent=agent)
        return run_id


async def init_scheduler() -> JobScheduler:
    """Initialize and start the global scheduler."""
    global _scheduler_instance
    _scheduler_instance = JobScheduler()
    await _scheduler_instance.start()
    return _scheduler_instance


async def shutdown_scheduler() -> None:
    """Shutdown the global scheduler."""
    global _scheduler_instance
    if _scheduler_instance:
        await _scheduler_instance.shutdown()
        _scheduler_instance = None
