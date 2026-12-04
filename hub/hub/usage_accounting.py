"""Durable, idempotent recording for normalized per-turn usage."""

from __future__ import annotations

import dataclasses
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import case, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import pricing
from . import spend as spend_module
from .db.models import Agent, Project, Run, TurnUsage, WorkerInvocation
from .runner_events import AccountingSample
from .utils import short_id

logger = logging.getLogger(__name__)

#: Rows read looking for the project's newest qualifying Copilot reading (design D8). A page,
#: not everything: a long-lived project's `turn_usage` history should not be scanned in full
#: just to fill one `resetsAt`.
_PRIOR_QUOTA_PAGE = 50


async def record_turn_usage(
    db: AsyncSession,
    *,
    run_id: str,
    project_id: str,
    agent: str,
    # Optional because the two paths that end a run without ever parsing its output — a crash the
    # next Hub start reconciles, and an unhandled error mid-turn — may have no runner name to give.
    # An outcome recorded without one is still an outcome; refusing to record it was the defect.
    runner: Optional[str],
    sample: Optional[AccountingSample],
    estimated_input_tokens: Optional[int] = None,
) -> TurnUsage:
    """Add one accounting outcome for a run, returning the existing row on retry.

    The caller owns the transaction so run completion and accounting can commit together.
    `estimated_input_tokens` (F697) is kept only on an `unavailable` row: a measured turn has its
    own figures, and an estimate is never one of them.
    """
    result = await db.execute(select(TurnUsage).where(TurnUsage.run_id == run_id))
    existing = result.scalar_one_or_none()
    if existing is not None:
        return existing

    measured = sample is not None and sample.total_tokens is not None
    # spend-units D1: priced once, here, and never again (FR-6). Tokens price only a measured
    # turn, as only a measured turn stores them; credits price whatever charge was kept.
    priced = (
        pricing.estimate(
            runner,
            sample.model,
            input_tokens=sample.input_tokens if measured else None,
            cached_input_tokens=sample.cache_read_tokens if measured else None,
            output_tokens=sample.output_tokens if measured else None,
            ai_nano_aiu=sample.ai_nano_aiu,
        )
        if sample is not None
        else None
    )
    if priced is None and sample is not None and (sample.reported_estimate_usd_micros or 0) > 0:
        # The runner's own price for the turn (OpenCode's `cost.amount`, FR-12): an estimate,
        # stored only above zero, so a free model's turn shows its tokens and never $0.
        priced = pricing.Estimate(
            usd_micros=int(sample.reported_estimate_usd_micros or 0),
            price_ref=f"{runner}:reported",
        )
    billing = (
        pricing.claude_billing(runner, sample.api_key_source, sample.allowance)
        if sample is not None
        else pricing.claude_billing(runner, None, None)
    )
    row = TurnUsage(
        id=f"usage-{short_id()}",
        run_id=run_id,
        project_id=project_id,
        agent=agent,
        status="measured" if measured else "unavailable",
        runner=runner,
        model=sample.model if sample is not None else None,
        input_tokens=sample.input_tokens if measured and sample is not None else None,
        output_tokens=sample.output_tokens if measured and sample is not None else None,
        total_tokens=sample.total_tokens if measured and sample is not None else None,
        cache_read_tokens=sample.cache_read_tokens if measured and sample is not None else None,
        cache_write_tokens=sample.cache_write_tokens if measured and sample is not None else None,
        reasoning_tokens=sample.reasoning_tokens if measured and sample is not None else None,
        api_equivalent_usd_micros=(
            sample.api_equivalent_usd_micros if sample is not None else None
        ),
        allowance=sample.allowance if sample is not None else None,
        # Copilot credits (design D5): written whether or not the turn is `measured`, unlike
        # the token fields above — a quota-refused turn has no tokens but may still carry a
        # settled charge or a session total worth keeping as the next run's baseline.
        ai_nano_aiu=sample.ai_nano_aiu if sample is not None else None,
        premium_requests=sample.premium_requests if sample is not None else None,
        session_nano_aiu_total=sample.session_nano_aiu_total if sample is not None else None,
        session_premium_requests_total=(
            sample.session_premium_requests_total if sample is not None else None
        ),
        session_totals=sample.session_totals if sample is not None else None,
        estimated_input_tokens=None if measured else estimated_input_tokens,
        estimated_usd_micros=priced.usd_micros if priced is not None else None,
        price_ref=priced.price_ref if priced is not None else None,
        billing=billing,
    )
    db.add(row)
    await db.flush()
    # Every end of every run records its accounting here, in the transaction that ends the run, so
    # this is where its trace is closed (trace-1019, D1): one place, not one per end site.
    from . import traces

    try:
        await traces.finish_run(db, run_id, row)
    except Exception:  # noqa: BLE001 -- the run's end is recorded whatever its trace does
        logger.warning("closing the trace of run %s failed", run_id, exc_info=True)
    return row


# F678: what a Claude result reports for its session, in `AccountingSample`'s own field names.
SESSION_TOTAL_FIELDS = (
    "api_equivalent_usd_micros",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
# The first CLI whose `total_cost_usd` and `modelUsage` run across `--resume` (its changelog: "a
# headless resume ... starting the session's cost and usage totals at zero; headless sessions now
# save their totals at exit"). Before it they are the process's own, which is the turn's.
CLAUDE_CUMULATIVE_SINCE = (2, 1, 277)
_VERSION_RE = re.compile(r"^\s*(\d+)\.(\d+)\.(\d+)")


def _version(text: Optional[str]) -> Optional[Tuple[int, ...]]:
    match = _VERSION_RE.match(text or "")
    return tuple(int(part) for part in match.groups()) if match else None


def _as_turn(sample: AccountingSample, values: Dict[str, Optional[int]]) -> AccountingSample:
    return dataclasses.replace(sample, **{name: values.get(name) for name in SESSION_TOTAL_FIELDS})


async def settle_claude_session_totals(
    db: AsyncSession,
    sample: Optional[AccountingSample],
    *,
    project_id: str,
    agent: str,
    session_id: Optional[str],
    runner_version: Optional[str],
) -> Optional[AccountingSample]:
    """This turn's own accounting, from the session totals its runner reported (F678, D2-D4).

    On a CLI before 2.1.277 the totals are the process's, so the turn's, subagents included. On
    2.1.277 or later, or an unknown version, they run across the session: the turn is the totals
    minus the last recorded totals of the same `Run.session_id` (by insertion order, as
    `copilot_session_baseline` reads), unless a total went down, which says counting restarted
    and the totals are the turn's. A session's first turn is its totals. A session with earlier
    turns but no recorded totals (written before the Hub kept them) has no baseline: the turn
    keeps its own `usage` tokens and records no cost; a turn that did not complete and recorded
    no totals is passed over (F1145). A sample with no totals is returned as it came. Never raises: on a failed read the sample is returned unchanged, logged.
    """
    if sample is None or not sample.session_totals:
        return sample
    totals = sample.session_totals
    version = _version(runner_version)
    if (version is not None and version < CLAUDE_CUMULATIVE_SINCE) or session_id is None:
        return _as_turn(sample, totals)
    try:
        rows = (
            await db.execute(
                select(TurnUsage.session_totals, Run.status)
                .select_from(TurnUsage)
                .join(Run, Run.id == TurnUsage.run_id)
                .where(
                    TurnUsage.project_id == project_id,
                    TurnUsage.agent == agent,
                    Run.session_id == session_id,
                )
                .order_by(literal_column("turn_usage.rowid").desc())
            )
        ).all()
    except Exception:
        logger.exception(
            "settle_claude_session_totals failed for project=%s agent=%s session=%s",
            project_id,
            agent,
            session_id,
        )
        return sample
    # F1145: a turn that ended before its final report (BLAOP-6's failed run) reported no totals
    # and saved none to the session, so it neither is a baseline nor hides an older one.
    rows = [row for row in rows if isinstance(row[0], dict) or row[1] == "completed"]
    if not rows:
        return _as_turn(sample, totals)
    baseline = next((row[0] for row in rows if isinstance(row[0], dict)), None)
    if baseline is None:
        return dataclasses.replace(sample, api_equivalent_usd_micros=None)
    turn: Dict[str, Optional[int]] = {}
    for name in SESSION_TOTAL_FIELDS:
        now, before = totals.get(name), baseline.get(name)
        if now is None or before is None:
            turn[name] = now
        elif now < before:
            return _as_turn(sample, totals)
        else:
            turn[name] = now - before
    return _as_turn(sample, turn)


#: The key an OpenCode sample's `session_totals` carries: the session's cost as OpenCode last
#: reported it, in micro-dollars (`opencode_acp.SESSION_COST_KEY`).
OPENCODE_SESSION_COST_KEY = "opencode_cost_usd_micros"


async def settle_opencode_cost(
    db: AsyncSession,
    sample: Optional[AccountingSample],
    *,
    project_id: str,
    agent: str,
    session_id: Optional[str],
) -> Optional[AccountingSample]:
    """This OpenCode turn's dollar estimate, from the session cost its `usage_update` reported
    (FR-12). The reported cost runs across the session, so the turn is it minus the last recorded
    cost of the same session (by insertion order), or all of it on the session's first recorded
    turn; a cost that went down says counting restarted, and is the turn's. Set only above zero.
    Acts only on a sample carrying the key; never raises (on a failed read, no estimate)."""
    totals = sample.session_totals if sample is not None else None
    if not isinstance(totals, dict) or OPENCODE_SESSION_COST_KEY not in totals:
        return sample
    assert sample is not None
    now = totals.get(OPENCODE_SESSION_COST_KEY)
    if not isinstance(now, int):
        return sample
    before: Optional[int] = None
    if session_id is not None:
        try:
            rows = (
                await db.execute(
                    select(TurnUsage.session_totals)
                    .select_from(TurnUsage)
                    .join(Run, Run.id == TurnUsage.run_id)
                    .where(
                        TurnUsage.project_id == project_id,
                        TurnUsage.agent == agent,
                        Run.session_id == session_id,
                    )
                    .order_by(literal_column("turn_usage.rowid").desc())
                )
            ).all()
        except Exception:
            logger.exception(
                "settle_opencode_cost failed for project=%s agent=%s session=%s",
                project_id,
                agent,
                session_id,
            )
            return sample
        for (row_totals,) in rows:
            value = (
                row_totals.get(OPENCODE_SESSION_COST_KEY) if isinstance(row_totals, dict) else None
            )
            if isinstance(value, int):
                before = value
                break
    turn = now if before is None or now < before else now - before
    return dataclasses.replace(sample, reported_estimate_usd_micros=turn if turn > 0 else None)


async def copilot_session_baseline(
    db: AsyncSession, project_id: str, agent: str, session_id: Optional[str]
) -> Optional[Tuple[int, Optional[float]]]:
    """The last-written `turn_usage` row's session totals for this Copilot session (design D4).

    "Last written" means `ORDER BY turn_usage.rowid DESC` — insertion order — not `observed_at`,
    which a clock stepping backwards between two runs of the same session can reorder (review
    2026-09-28, finding 3). `turn_usage` has a `String` primary key, so it is a rowid table, as
    `_approval_outcome` relies on for `spec_document_events` (`api/v1/spec.py:262-281`).

    Returns None when there is no such row, or on any exception, logged.
    """
    if session_id is None:
        return None
    try:
        row = (
            await db.execute(
                select(TurnUsage.session_nano_aiu_total, TurnUsage.session_premium_requests_total)
                .select_from(TurnUsage)
                .join(Run, Run.id == TurnUsage.run_id)
                .where(
                    TurnUsage.project_id == project_id,
                    TurnUsage.agent == agent,
                    Run.session_id == session_id,
                    TurnUsage.session_nano_aiu_total.isnot(None),
                )
                .order_by(literal_column("turn_usage.rowid").desc())
                .limit(1)
            )
        ).first()
    except Exception:
        logger.exception(
            "copilot_session_baseline failed for project=%s agent=%s session=%s",
            project_id,
            agent,
            session_id,
        )
        return None
    if row is None:
        return None
    nano_aiu, premium = row
    return int(nano_aiu), premium


async def copilot_prior_quota_reading(
    db: AsyncSession, project_id: str, *, now: Optional[datetime] = None
) -> Optional[Dict[str, Any]]:
    """The project's newest Copilot allowance reading whose `resetsAt` is still ahead, read
    across **every agent** (design D8, review finding 1(b)): a quota refusal lands on a run's
    first call, which has no `assistant.usage` and so no snapshot of its own, and the quota is
    per GitHub account, so another of the project's Copilot agents states the same reset.
    `ORDER BY turn_usage.rowid DESC`, as `copilot_session_baseline` reads insertion order
    (review finding 3) — not `observed_at`. Returns None on no qualifying row, or on any
    exception, logged.
    """
    current = now if now is not None else datetime.now(timezone.utc)
    try:
        rows = (
            (
                await db.execute(
                    select(TurnUsage.allowance)
                    .where(TurnUsage.project_id == project_id, TurnUsage.runner == "copilot")
                    .order_by(literal_column("turn_usage.rowid").desc())
                    .limit(_PRIOR_QUOTA_PAGE)
                )
            )
            .scalars()
            .all()
        )
    except Exception:
        logger.exception("copilot_prior_quota_reading failed for project=%s", project_id)
        return None
    for allowance in rows:
        if not isinstance(allowance, dict):
            continue
        resets_at = allowance.get("resetsAt")
        if isinstance(resets_at, bool) or not isinstance(resets_at, (int, float)):
            continue
        if resets_at > current.timestamp():
            return allowance
    return None


async def settle_copilot_credits(
    db: AsyncSession,
    sample: Optional[AccountingSample],
    *,
    project_id: str,
    agent: str,
    session_id: Optional[str],
) -> Optional[AccountingSample]:
    """Design D4: credits are the larger of the session-checkpoint difference across runs and
    this run's own per-call sum — never charged twice, never negative, correct whether or not
    the session's checkpoint continues counting after a `session/load`.

    Acts on every sample whose `credit_session_new` is not None (only `CopilotUsageLedger.finish`
    sets it); any other sample is returned unchanged. Never raises: a failed baseline read is "no
    baseline" (`copilot_session_baseline` already returns None for that), and any other exception
    here is logged, returning `sample` with its ledger-provisional per-call credits untouched.
    """
    if sample is None or sample.credit_session_new is None:
        return sample

    try:
        if sample.credit_session_new:
            baseline_total: Optional[int] = 0
            baseline_premium: Optional[float] = 0.0
        else:
            baseline = await copilot_session_baseline(db, project_id, agent, session_id)
            if baseline is None:
                baseline_total, baseline_premium = None, None
            else:
                baseline_total, baseline_premium = baseline

        per_call = sample.ai_nano_aiu  # the ledger's provisional per-call sum, or None
        checkpoint_total = sample.session_nano_aiu_total
        checkpoint_premium = sample.session_premium_requests_total

        diff: Optional[int] = (
            checkpoint_total - baseline_total
            if checkpoint_total is not None and baseline_total is not None
            else None
        )

        if diff is not None and diff >= (per_call or 0):
            ai_nano_aiu: Optional[int] = diff
            premium_requests: Optional[float] = None
            if checkpoint_premium is not None and baseline_premium is not None:
                premium_diff = checkpoint_premium - baseline_premium
                if premium_diff >= 0:
                    premium_requests = premium_diff
        else:
            ai_nano_aiu = per_call
            premium_requests = None

        # The fallback stores the total it reached, so the next run's difference doesn't charge
        # the same spend again (D4). A run that saw a checkpoint always stores that checkpoint's
        # own totals, whichever figure it was charged.
        if checkpoint_total is not None:
            stored_total: Optional[int] = checkpoint_total
            stored_premium: Optional[float] = checkpoint_premium
        elif per_call is not None and baseline_total is not None:
            stored_total = baseline_total + per_call
            stored_premium = None
        else:
            stored_total = None
            stored_premium = None

        # D8: the ledger could not read the project's prior reading (D2, no database), so a
        # refused run with none of its own named no `resetsAt`. Fill it now, only when this run
        # is already `rejected` and still carries none — never for an `allowed` reading, and
        # never overwriting a `resetsAt` this run's own snapshot already named.
        allowance = sample.allowance
        if (
            isinstance(allowance, dict)
            and allowance.get("status") == "rejected"
            and "resetsAt" not in allowance
        ):
            prior = await copilot_prior_quota_reading(db, project_id)
            if prior is not None:
                allowance = dict(allowance, resetsAt=prior.get("resetsAt"))

        return dataclasses.replace(
            sample,
            allowance=allowance,
            ai_nano_aiu=ai_nano_aiu,
            premium_requests=premium_requests,
            session_nano_aiu_total=stored_total,
            session_premium_requests_total=stored_premium,
        )
    except Exception:
        logger.exception(
            "settle_copilot_credits failed for project=%s agent=%s session=%s",
            project_id,
            agent,
            session_id,
        )
        return sample


def _summary_from_row(row: Any, *, agent: Optional[str] = None) -> Dict[str, Any]:
    measured_turns = int(row.measured_turns or 0)
    summary: Dict[str, Any] = {
        "input_tokens": (
            int(row.input_tokens) if measured_turns and row.input_tokens is not None else None
        ),
        "output_tokens": (
            int(row.output_tokens) if measured_turns and row.output_tokens is not None else None
        ),
        "total_tokens": (
            int(row.total_tokens) if measured_turns and row.total_tokens is not None else None
        ),
        "measured_turns": measured_turns,
        "unavailable_turns": int(row.unavailable_turns or 0),
        # F697: the estimated input of unavailable turns' interrupted calls. Apart from every
        # measured figure above, and never counted toward the budget; null when none was made.
        "estimated_input_tokens": (
            int(row.estimated_input_tokens) if row.estimated_input_tokens is not None else None
        ),
        "api_equivalent_usd_micros": (
            int(row.api_equivalent_usd_micros)
            if row.api_equivalent_usd_micros is not None
            else None
        ),
        "unpriced_turns": int(row.unpriced_turns or 0),
        # Copilot's credits (D5, D6): null where no turn reported one, never a zero.
        "ai_nano_aiu": int(row.ai_nano_aiu) if row.ai_nano_aiu is not None else None,
        "premium_requests": (
            float(row.premium_requests) if row.premium_requests is not None else None
        ),
    }
    if agent is not None:
        summary = {"agent": agent, **summary}
    return summary


def _aggregate_columns() -> tuple[Any, ...]:
    measured = TurnUsage.status == "measured"
    unavailable = TurnUsage.status == "unavailable"
    return (
        func.sum(case((measured, TurnUsage.input_tokens), else_=None)).label("input_tokens"),
        func.sum(case((measured, TurnUsage.output_tokens), else_=None)).label("output_tokens"),
        func.sum(case((measured, TurnUsage.total_tokens), else_=None)).label("total_tokens"),
        func.sum(case((measured, 1), else_=0)).label("measured_turns"),
        func.sum(case((unavailable, 1), else_=0)).label("unavailable_turns"),
        func.sum(case((unavailable, TurnUsage.estimated_input_tokens), else_=None)).label(
            "estimated_input_tokens"
        ),
        func.sum(TurnUsage.api_equivalent_usd_micros).label("api_equivalent_usd_micros"),
        # A turn with neither a reported nor an estimated figure (spend-units FR-5).
        func.sum(
            case(
                (
                    TurnUsage.api_equivalent_usd_micros.is_(None)
                    & TurnUsage.estimated_usd_micros.is_(None),
                    1,
                ),
                else_=0,
            )
        ).label("unpriced_turns"),
        func.sum(TurnUsage.ai_nano_aiu).label("ai_nano_aiu"),
        func.sum(TurnUsage.premium_requests).label("premium_requests"),
    )


#: The largest token budget the database can store: SQLite's INTEGER is a signed 64-bit value, and
#: a larger one raised at commit, answering 500 (F670). Both doors that set a budget refuse past it.
MAX_TOKEN_BUDGET = 2**63 - 1


#: The mender's agent name (`stalls.MENDER`): its turns count as manager work, a workers line.
MENDER_KIND = "mender"


#: Worker outcomes for a call that spawned, so it cost something whether or not it reported usage.
#: The others (`unsupported_cli`, `unknown_model`, `spawn_failed`, `budget_exhausted`) never ran.
_SPAWNED_WORKER_OUTCOMES = ("ok", "nonzero_exit", "timeout", "unparseable", "schema_invalid")


def _plus(*values: Any) -> Any:
    """The sum of the known values; None only when none is known (unknown is never zero)."""
    known = [value for value in values if value is not None]
    return sum(known) if known else None


async def _worker_lines(
    db: AsyncSession, project_id: str, *, since: Optional[datetime] = None
) -> List[Dict[str, Any]]:
    """One line per worker kind, ordered by kind (F240): what the Hub spent outside the turns.

    `input_tokens` is normalised as a turn's is (the total less the output, so a Claude worker's
    cache counts as input), and only a call with a total contributes tokens. A *measured* call has
    a total; a *credited* one spawned and reported Copilot credits but no tokens, which is all a
    Copilot one-shot call reports (F665); an *unmeasured* one spawned and reported neither. A call
    that never spawned is none of the three.
    """
    measured = WorkerInvocation.total_tokens.is_not(None)
    spawned_without_tokens = WorkerInvocation.total_tokens.is_(None) & WorkerInvocation.outcome.in_(
        _SPAWNED_WORKER_OUTCOMES
    )
    reported_credits = WorkerInvocation.ai_nano_aiu.is_not(
        None
    ) | WorkerInvocation.premium_requests.is_not(None)
    credited = spawned_without_tokens & reported_credits
    unmeasured = spawned_without_tokens & ~reported_credits
    rows = await db.execute(
        select(
            WorkerInvocation.kind,
            func.sum(
                case(
                    (
                        measured,
                        WorkerInvocation.total_tokens
                        - func.coalesce(WorkerInvocation.output_tokens, 0),
                    ),
                    else_=None,
                )
            ).label("input_tokens"),
            func.sum(case((measured, WorkerInvocation.output_tokens), else_=None)).label(
                "output_tokens"
            ),
            func.sum(WorkerInvocation.total_tokens).label("total_tokens"),
            func.sum(case((measured, 1), else_=0)).label("measured_calls"),
            func.sum(case((credited, 1), else_=0)).label("credited_calls"),
            func.sum(case((unmeasured, 1), else_=0)).label("unmeasured_calls"),
            func.sum(WorkerInvocation.cost_usd_micros).label("api_equivalent_usd_micros"),
            func.sum(WorkerInvocation.ai_nano_aiu).label("ai_nano_aiu"),
            func.sum(WorkerInvocation.premium_requests).label("premium_requests"),
        )
        .where(
            WorkerInvocation.project_id == project_id,
            *([WorkerInvocation.created_at >= since] if since is not None else []),
        )
        .group_by(WorkerInvocation.kind)
        .order_by(WorkerInvocation.kind)
    )
    return [
        {
            "kind": row.kind,
            "input_tokens": int(row.input_tokens) if row.input_tokens is not None else None,
            "output_tokens": int(row.output_tokens) if row.output_tokens is not None else None,
            "total_tokens": int(row.total_tokens) if row.total_tokens is not None else None,
            "measured_calls": int(row.measured_calls or 0),
            "credited_calls": int(row.credited_calls or 0),
            "unmeasured_calls": int(row.unmeasured_calls or 0),
            "api_equivalent_usd_micros": (
                int(row.api_equivalent_usd_micros)
                if row.api_equivalent_usd_micros is not None
                else None
            ),
            # Copilot's own units (F665): null where no call of the kind reported one.
            "ai_nano_aiu": int(row.ai_nano_aiu) if row.ai_nano_aiu is not None else None,
            "premium_requests": (
                float(row.premium_requests) if row.premium_requests is not None else None
            ),
        }
        for row in rows.all()
    ]


async def used_tokens(db: AsyncSession, project_id: str) -> Optional[int]:
    """Every token the Hub has spent for the project: measured turns plus worker calls (F240).

    The one figure the budget is held against, read the same by the scheduling hot path, the
    accounting snapshot and the budget update.
    """
    turns = await db.scalar(
        select(func.sum(TurnUsage.total_tokens)).where(
            TurnUsage.project_id == project_id,
            TurnUsage.status == "measured",
        )
    )
    workers = await db.scalar(
        select(func.sum(WorkerInvocation.total_tokens)).where(
            WorkerInvocation.project_id == project_id
        )
    )
    return _plus(turns, workers)


def budget_state(limit_tokens: Optional[int], used_tokens: Optional[int]) -> Dict[str, Any]:
    used = used_tokens or 0
    return {
        "limit_tokens": limit_tokens,
        "used_tokens": used,
        "remaining_tokens": (max(0, limit_tokens - used) if limit_tokens is not None else None),
        "exhausted": limit_tokens is not None and used >= limit_tokens,
    }


async def accounting_snapshot(
    db: AsyncSession, project_id: str, *, recent_limit: int = 50
) -> Dict[str, Any]:
    """Derive project/agent totals and presentation state from immutable usage rows."""
    project = await db.get(Project, project_id)
    if project is None:
        raise ValueError(f"project {project_id!r} does not exist")

    project_result = await db.execute(
        select(*_aggregate_columns()).where(TurnUsage.project_id == project_id)
    )
    project_summary = _summary_from_row(project_result.one())
    # The project's figures include what the Hub spent outside the turns (F240); the agents' and a
    # conversation's stay turns only. `measured_turns` and `unavailable_turns` stay turn counts.
    workers = await _worker_lines(db, project_id)
    # Copilot's credits too (F665): `project` = the agents + the worker lines, by construction.
    for figure in (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "api_equivalent_usd_micros",
        "ai_nano_aiu",
        "premium_requests",
    ):
        project_summary[figure] = _plus(
            project_summary[figure], *(line[figure] for line in workers)
        )

    # The Hub's mender is the agent marked `hub_role == "mender"`; a project's own agent that
    # merely shares the name is an ordinary agent (stalls.HUB_ROLE).
    mender_names = [
        a.name
        for a in (await db.execute(select(Agent).where(Agent.project_id == project_id)))
        .scalars()
        .all()
        if (a.config or {}).get("hub_role") == MENDER_KIND
    ]
    agent_result = await db.execute(
        select(TurnUsage.agent, *_aggregate_columns())
        .where(TurnUsage.project_id == project_id, TurnUsage.agent.not_in(mender_names))
        .group_by(TurnUsage.agent)
        .order_by(TurnUsage.agent)
    )
    agents: List[Dict[str, Any]] = [
        _summary_from_row(row, agent=row.agent) for row in agent_result.all()
    ]
    # The mender is the Hub's own manager work (FR-11): its turns are a workers line, not an
    # agent's. The project figures above already hold them, so the line is added after, not summed.
    mender_row = (
        await db.execute(
            select(*_aggregate_columns()).where(
                TurnUsage.project_id == project_id, TurnUsage.agent.in_(mender_names)
            )
        )
    ).one()
    mender = _summary_from_row(mender_row)
    if mender["measured_turns"] or mender["unavailable_turns"]:
        workers = sorted(
            [
                *workers,
                {
                    "kind": MENDER_KIND,
                    "input_tokens": mender["input_tokens"],
                    "output_tokens": mender["output_tokens"],
                    "total_tokens": mender["total_tokens"],
                    "measured_calls": mender["measured_turns"],
                    "credited_calls": 0,
                    "unmeasured_calls": mender["unavailable_turns"],
                    "api_equivalent_usd_micros": mender["api_equivalent_usd_micros"],
                    "ai_nano_aiu": mender["ai_nano_aiu"],
                    "premium_requests": mender["premium_requests"],
                },
            ],
            key=lambda line: line["kind"],
        )

    # The `spend` object beside each figure (spend-units D4): by agent, by worker kind, and the
    # project's as their sum, so `project` = agents + workers holds for it as for the others.
    agent_spend = await _turn_spends(db, project_id)
    worker_spend = await _worker_spends(db, project_id)
    project_spend = spend_module.Spend()
    for tally in (*agent_spend.values(), *worker_spend.values()):
        project_spend.merge(tally)
    project_summary["spend"] = project_spend.view()
    for line in agents:
        line["spend"] = agent_spend.get(line["agent"], spend_module.Spend()).view()
    mender_spend = spend_module.Spend()
    for name in mender_names:
        if name in agent_spend:
            mender_spend.merge(agent_spend[name])
    for line in workers:
        tally = mender_spend if line["kind"] == MENDER_KIND else worker_spend.get(line["kind"])
        line["spend"] = (tally or spend_module.Spend()).view()

    recent_result = await db.execute(
        select(TurnUsage)
        .where(TurnUsage.project_id == project_id)
        .order_by(TurnUsage.observed_at.desc(), TurnUsage.id.desc())
        .limit(recent_limit)
    )
    recent_rows = list(recent_result.scalars().all())
    recent_turns = [
        {
            "id": row.id,
            "run_id": row.run_id,
            "agent": row.agent,
            "status": row.status,
            "runner": row.runner,
            "model": row.model,
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "total_tokens": row.total_tokens,
            "cache_read_tokens": row.cache_read_tokens,
            "cache_write_tokens": row.cache_write_tokens,
            "reasoning_tokens": row.reasoning_tokens,
            "estimated_input_tokens": row.estimated_input_tokens,
            "api_equivalent_usd_micros": row.api_equivalent_usd_micros,
            "allowance": row.allowance if isinstance(row.allowance, dict) else None,
            "observed_at": row.observed_at.isoformat(),
            "ai_nano_aiu": row.ai_nano_aiu,
            "premium_requests": row.premium_requests,
            "estimated_usd_micros": row.estimated_usd_micros,
            "billing": row.billing,
            "spend": spend_module.of_usages([row]),
        }
        for row in recent_rows
    ]
    latest_allowance_row = next(
        (row for row in recent_rows if isinstance(row.allowance, dict)), None
    )
    latest_allowance = latest_allowance_row.allowance if latest_allowance_row else None
    cost = project_summary["api_equivalent_usd_micros"]
    total = project_summary["total_tokens"]
    if latest_allowance is not None:
        preferred_display = {
            "kind": "allowance",
            "label": "Rate-limit allowance",
            "allowance": latest_allowance,
            # Whose allowance it is: the row's own runner, so a label never names the wrong one.
            "runner": latest_allowance_row.runner,
        }
    elif cost is not None:
        preferred_display = {
            "kind": "api_equivalent",
            "label": "API-equivalent estimate",
            "usd_micros": cost,
            "unpriced_turns": project_summary["unpriced_turns"],
        }
    elif (
        project_summary["ai_nano_aiu"] is not None
        or project_summary["premium_requests"] is not None
    ):
        # After a reported cost, before tokens (F665, D3): with no reading and no cost, Copilot's
        # credits are the unit this project's spend is known in. It follows the data, not the
        # dominant runner (wpc6-c), so worker credits alone count (wpc6-f).
        preferred_display = {
            "kind": "credits",
            "label": "AI credits",
            "runner": "copilot",
            "ai_nano_aiu": project_summary["ai_nano_aiu"],
            "premium_requests": project_summary["premium_requests"],
        }
    elif total is not None:
        preferred_display = {"kind": "tokens", "label": "Tokens", "total_tokens": total}
    else:
        preferred_display = {"kind": "unavailable", "label": "Usage unavailable"}

    return {
        "project": project_summary,
        "agents": agents,
        "workers": workers,
        "budget": budget_state(project.token_budget, total),
        "preferred_display": preferred_display,
        "recent_turns": recent_turns,
    }


async def _turn_spends(
    db: AsyncSession, project_id: str, *where: Any
) -> Dict[str, "spend_module.Spend"]:
    """`{agent: Spend}` over the project's turns (narrowed by *where*)."""
    result: Dict[str, spend_module.Spend] = {}
    for row in await db.execute(
        select(TurnUsage.agent.label("owner"), *spend_module.grouped_columns(TurnUsage))
        .where(TurnUsage.project_id == project_id, *where)
        .group_by(TurnUsage.agent, TurnUsage.runner)
    ):
        result.setdefault(row.owner, spend_module.Spend()).add_group(row)
    return result


async def _worker_spends(db: AsyncSession, project_id: str) -> Dict[str, "spend_module.Spend"]:
    """`{worker kind: Spend}` over the project's worker calls."""
    result: Dict[str, spend_module.Spend] = {}
    for row in await db.execute(
        select(
            WorkerInvocation.kind.label("owner"),
            *spend_module.grouped_columns(WorkerInvocation),
        )
        .where(WorkerInvocation.project_id == project_id)
        .group_by(WorkerInvocation.kind, WorkerInvocation.cli)
    ):
        result.setdefault(row.owner, spend_module.Spend()).add_group(row)
    return result


async def conversation_usage(
    db: AsyncSession, project_id: str, conversation_id: str
) -> Dict[str, Any]:
    """Aggregate usage across every run in one conversation.

    Unlike `accounting_snapshot`'s `recent_turns`, this is not capped at the last N rows — a
    conversation's own turns can fall out of the project-wide recent window long before the
    conversation is done, so the rollup shown for it has to be a real aggregate, not a slice.
    """
    result = await db.execute(
        select(*_aggregate_columns())
        .select_from(TurnUsage)
        .join(Run, Run.id == TurnUsage.run_id)
        .where(TurnUsage.project_id == project_id, Run.conversation_id == conversation_id)
    )
    summary = _summary_from_row(result.one())
    tally = spend_module.Spend()
    for row in await db.execute(
        select(*spend_module.grouped_columns(TurnUsage))
        .select_from(TurnUsage)
        .join(Run, Run.id == TurnUsage.run_id)
        .where(TurnUsage.project_id == project_id, Run.conversation_id == conversation_id)
        .group_by(TurnUsage.runner)
    ):
        tally.add_group(row)
    summary["spend"] = tally.view()
    return summary


async def project_budget_state(db: AsyncSession, project_id: str) -> Dict[str, Any]:
    """Return the lightweight budget facts needed on the turn-scheduling hot path."""
    project = await db.get(Project, project_id)
    if project is None:
        raise ValueError(f"project {project_id!r} does not exist")
    return budget_state(project.token_budget, await used_tokens(db, project_id))
