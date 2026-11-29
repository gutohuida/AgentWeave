"""A project's traces: list, read, export as OTLP JSON, clear, and the OTLP push settings.

`a-run-is-a-trace-you-can-export` (trace-1019). Operator routes, on the project credential. The
fixed paths (`export`, `settings`, `by-run`) are declared before `/{trace_id}` so none of them is
read as a trace id.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ... import history_retention, readable_ids, trace_export, trace_retention, traces, work_tally
from ...auth import get_project
from ...db.engine import async_session_factory, get_session
from ...db.models import Agent, HistoryPolicy, JobRun, Loop, Run, Task, TraceSettings
from ...schemas.common import RequestModel

router = APIRouter(prefix="/traces", tags=["traces"])

MAX_PAGE = 2000


def _bounds(since: Optional[str], until: Optional[str]):
    try:
        start, end = traces.parse_bound(since), traces.parse_bound(until)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if start is not None and end is not None and end <= start:
        raise HTTPException(status_code=422, detail="`until` must be after `since`")
    return start, end


async def _run_ids(
    session: AsyncSession,
    project_id: str,
    run_id: Optional[str],
    task_id: Optional[str],
    conversation_id: Optional[str],
    agent: Optional[str],
    build_id: Optional[str] = None,
    profile: Optional[str] = None,
    loop_id: Optional[str] = None,
) -> Optional[List[str]]:
    """The runs the run-side filters leave, or None when none is in force."""
    if not (run_id or task_id or conversation_id or build_id or agent or profile or loop_id):
        return None
    query = select(Run.id).where(Run.project_id == project_id)
    if run_id:
        query = query.where(Run.id == run_id)
    if task_id:
        task_id = await readable_ids.resolve(session, project_id, task_id)
        query = query.where(Run.task_id == task_id)
    if conversation_id:
        query = query.where(Run.conversation_id == conversation_id)
    if build_id:
        # The runs the build's card counts: task-bound, stall-scoped and the lead's.
        try:
            whole = await work_tally.tally(session, project_id, build_id=build_id)
        except LookupError:
            whole = {"build_runs": {}}
        query = query.where(Run.id.in_(whole["build_runs"].get(build_id, [])))
    if agent:
        query = query.where(Run.agent == agent)
    if profile:
        # The profile's own runs and those of every agent folded into it (D5).
        folded = select(Agent.name).where(
            Agent.project_id == project_id, Agent.folded_into == profile
        )
        query = query.where(or_(Run.agent == profile, Run.agent.in_(folded)))
    if loop_id:
        # The runs on the flow's tasks, and those in conversations its firings opened (D5), so an
        # unbound firing is listed too. Read from the rows, so a stopped or archived flow keeps
        # its runs.
        loop_tasks = select(Task.id).where(Task.project_id == project_id, Task.loop_id == loop_id)
        firings = (
            select(JobRun.conversation_id)
            .join(Loop, Loop.job_id == JobRun.job_id)
            .where(
                Loop.id == loop_id,
                Loop.project_id == project_id,
                JobRun.conversation_id.isnot(None),
            )
        )
        query = query.where(or_(Run.task_id.in_(loop_tasks), Run.conversation_id.in_(firings)))
    return list((await session.execute(query)).scalars().all())


@router.get("")
async def list_project_traces(
    limit: int = Query(50, ge=1, le=200),
    before: Optional[str] = Query(None),
    run_id: Optional[str] = Query(None),
    task_id: Optional[str] = Query(None),
    conversation_id: Optional[str] = Query(None),
    build_id: Optional[str] = Query(None, description="The runs that worked a task of this build"),
    agent: Optional[str] = Query(None, max_length=64, description="Only this agent's runs"),
    profile: Optional[str] = Query(
        None, max_length=64, description="This profile's runs, those of names folded into it too"
    ),
    loop_id: Optional[str] = Query(
        None, max_length=64, description="The runs this flow started, on its tasks or firings"
    ),
    since: Optional[str] = Query(
        None, description="Started at or after: YYYY-MM-DD or ISO datetime"
    ),
    until: Optional[str] = Query(None, description="Started before: YYYY-MM-DD or ISO datetime"),
    operation: Optional[str] = Query(
        None,
        max_length=32,
        description="Only traces whose root is this operation: invoke_agent, chat, aw.request, ...",
    ),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """The project's traces, newest first. `task_id`/`conversation_id` select the traces of the
    runs that worked that task (or a task of that `build_id`) or ran in that conversation; `agent` one agent's runs, `profile` a profile's with the names folded into it, `loop_id` a flow's; `operation`
    one kind of trace; `since`/`until` the traces that started in that range."""
    project_id, _ = project
    start, end = _bounds(since, until)
    run_ids = await _run_ids(
        session, project_id, run_id, task_id, conversation_id, agent, build_id, profile, loop_id
    )
    try:
        return await traces.list_traces(
            session,
            project_id,
            limit=limit,
            before=before,
            run_ids=run_ids,
            operation=operation,
            since=start,
            until=end,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"`before` is not a cursor: {exc}") from exc


@router.get("/totals")
async def project_trace_totals(
    run_id: Optional[str] = Query(None),
    task_id: Optional[str] = Query(None),
    conversation_id: Optional[str] = Query(None),
    build_id: Optional[str] = Query(None),
    agent: Optional[str] = Query(None, max_length=64),
    profile: Optional[str] = Query(None, max_length=64),
    loop_id: Optional[str] = Query(None, max_length=64),
    since: Optional[str] = Query(None),
    until: Optional[str] = Query(None),
    operation: Optional[str] = Query(None, max_length=32),
    group_by: Optional[str] = Query(
        None, description="agent, model, task, conversation, kind or day"
    ),
    utc_offset: int = Query(
        0, ge=-14 * 60, le=14 * 60, description="The operator's UTC offset in minutes, for `day`"
    ),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Statistics over every trace the list's filters match (not one page), and per group with
    `group_by`: cost (unpriced runs left out and counted), duration, errors, then tokens, model
    and tool calls and waiting time. Takes the list route's filters, so both read the same set."""
    project_id, _ = project
    start, end = _bounds(since, until)
    run_ids = await _run_ids(
        session, project_id, run_id, task_id, conversation_id, agent, build_id, profile, loop_id
    )
    try:
        return await traces.trace_totals(
            session,
            project_id,
            run_ids=run_ids,
            operation=operation,
            since=start,
            until=end,
            group_by=group_by or None,
            utc_offset_minutes=utc_offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/export")
async def export_traces(
    since: Optional[str] = Query(None, description="YYYY-MM-DD or ISO datetime, inclusive"),
    until: Optional[str] = Query(None, description="YYYY-MM-DD or ISO datetime, exclusive"),
    project: Tuple[str, str] = Depends(get_project),
):
    """Every trace of the project that started in the range, as one OTLP/HTTP JSON
    `ExportTraceServiceRequest`, streamed a page at a time."""
    project_id, _ = project
    start, end = _bounds(since, until)
    label = "-".join(part for part in (since, until) if part) or "all"
    filename = f"traces-{project_id}-{label}.json".replace(":", "")
    return StreamingResponse(
        traces.stream_export(async_session_factory, project_id, start, end),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.delete("")
async def clear_project_traces(
    since: Optional[str] = Query(None),
    until: Optional[str] = Query(None),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Delete every trace of the project that started in the range (all of them with neither
    bound). Runs, conversations and their timelines are untouched."""
    project_id, _ = project
    start, end = _bounds(since, until)
    result = await traces.clear_traces(session, project_id, start, end)
    await session.commit()
    return result


class TraceSettingsUpdate(RequestModel):
    otlp_endpoint: Optional[str] = Field(default=None, max_length=1024)
    #: Replaces the whole set when given; values are never returned.
    otlp_headers: Optional[Dict[str, str]] = None
    export_enabled: Optional[bool] = None
    #: Record the operator's routine reads (the app's polling) and the SSE stream too (trace-D4).
    record_reads: Optional[bool] = None
    #: Days of spans the Hub keeps; null returns the project to the Hub's default
    #: (`the-database-stays-fast-as-history-grows` D4). Since `history-stays-bounded` (D1) this is
    #: the window of the project's `traces` history policy, not `trace_settings.retention_days`.
    retention_days: Optional[int] = Field(
        default=None,
        ge=trace_retention.MIN_RETENTION_DAYS,
        le=trace_retention.MAX_RETENTION_DAYS,
    )


async def _settings_body(session: AsyncSession, project_id: str) -> dict:
    row = await session.get(TraceSettings, project_id)
    policy = await session.get(HistoryPolicy, (project_id, "traces"))
    counts = traces.cached_trace_counts(project_id)
    return {
        "otlp_endpoint": row.otlp_endpoint if row else None,
        "otlp_header_names": sorted((row.otlp_headers or {}).keys()) if row else [],
        "export_enabled": bool(row.export_enabled) if row else False,
        "enabled_at": row.enabled_at.isoformat() if row and row.enabled_at else None,
        "last_export_at": row.last_export_at.isoformat() if row and row.last_export_at else None,
        "last_error": row.last_error if row else None,
        "exported_spans": row.exported_spans if row else 0,
        "record_reads": bool(row.record_reads) if row else False,
        "retention_days": history_retention.window_days(policy, "traces"),
        "retention_days_default": trace_retention.DEFAULT_RETENTION_DAYS,
        "retention_days_chosen": bool(policy is not None and policy.window_days is not None),
        **counts,
    }


@router.get("/settings")
async def get_trace_settings(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    return await _settings_body(session, project_id)


@router.put("/settings")
async def update_trace_settings(
    body: TraceSettingsUpdate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    row = await session.get(TraceSettings, project_id)
    if row is None:
        row = TraceSettings(project_id=project_id, otlp_headers={}, export_enabled=False)
        session.add(row)
    fields = body.model_fields_set
    if "otlp_endpoint" in fields:
        endpoint = (body.otlp_endpoint or "").strip() or None
        if endpoint is not None:
            parsed = urlparse(endpoint)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise HTTPException(
                    status_code=422,
                    detail="The OTLP endpoint must be an http(s) URL, e.g. http://127.0.0.1:4318",
                )
        row.otlp_endpoint = endpoint
    if "otlp_headers" in fields:
        headers = body.otlp_headers or {}
        for name in headers:
            if not name.strip() or any(ch in name for ch in ":\r\n"):
                raise HTTPException(status_code=422, detail=f"{name!r} is not a header name")
        row.otlp_headers = {name.strip(): value for name, value in headers.items()}
    if "export_enabled" in fields and body.export_enabled is not None:
        if body.export_enabled and not row.export_enabled:
            # Only spans that end from now on are pushed; the download is for history.
            row.enabled_at = datetime.now(timezone.utc)
            row.last_error = None
        row.export_enabled = body.export_enabled
    if "record_reads" in fields and body.record_reads is not None:
        row.record_reads = body.record_reads
    if "retention_days" in fields:
        policy = await history_retention.policy_row(session, project_id, "traces")
        policy.window_days = body.retention_days
    if row.export_enabled and not row.otlp_endpoint:
        raise HTTPException(status_code=422, detail="Set an OTLP endpoint before enabling export")
    await session.commit()
    traces.set_record_reads(project_id, bool(row.record_reads))
    if fields & {"otlp_endpoint", "otlp_headers", "export_enabled"}:
        # A saved export setting is tried at the next pass, not after the old endpoint's backoff.
        trace_export.forget_backoff(project_id)
    return await _settings_body(session, project_id)


@router.get("/by-run/{run_id}")
async def get_run_trace(
    run_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(500, ge=1, le=MAX_PAGE),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    found = await traces.get_trace(
        session, project_id, traces.trace_id_for_run(run_id), offset=offset, limit=limit
    )
    if found is None:
        raise HTTPException(status_code=404, detail="This run has no trace")
    return found


@router.get("/{trace_id}")
async def get_one_trace(
    trace_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(500, ge=1, le=MAX_PAGE),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    found = await traces.get_trace(session, project_id, trace_id, offset=offset, limit=limit)
    if found is None:
        raise HTTPException(status_code=404, detail="Trace not found")
    return found
