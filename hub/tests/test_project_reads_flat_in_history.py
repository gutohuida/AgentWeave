"""Every project read issues as many SQL statements on twice the history as on the original.

The guard the earlier per-slice tests (`test_spec_reads_once.py`, `test_lists_flat_in_history.py`,
`test_ledger_tally_scoped.py`, ...) could not be: each pinned the routes its own slice touched, so
a screen added later that queried once per build, task or document went unnoticed until the
operator's 2.5 GB database made overview take 4.6 s (2026-11-28, `the-hub-stays-fast-as-history-
grows`). Here the routes are not listed by hand. Every GET under `/projects/{project_id}/` with no
other path parameter is read from the app's own OpenAPI schema, so a route added tomorrow is
measured tomorrow.

Each route is answered once to warm what it caches, then counted, on a project holding a few rounds
of ordinary history (agents, conversations, runs, output, messages, queued input, questions,
tasks in every state, builds, events); then the history is doubled and the route counted again.
The poll memo (`read_memo`) is cleared before each answer, or the repeat would be served from it
with no statement at all. A route whose count grows is a query per item, and fails, unless
`GROWS` names it with why -- a known debt, written down where it can be paid. An entry there that
stops growing, or a route that no longer exists, fails too, so the lists only shrink.

What this does not see: a route whose per-item work only starts on rows this fixture does not
hold (spec documents and roadmaps are files, covered by `test_spec_reads_once.py`), and time. A
flat count on a small fixture says nothing about a route's cost on the operator's database; that is
`scripts/drive/d1128_reads_budget_drive.py`'s job, against a copy of it.
"""

import asyncio
import contextvars
from datetime import datetime, timedelta, timezone
from typing import Dict, Tuple

import pytest
from sqlalchemy import event

from hub import read_memo
from hub.conversations import new_conversation
from hub.db.engine import async_session_factory, engine
from hub.db.models import (
    AgentOutput,
    Build,
    EventLog,
    InboundQueueEntry,
    Message,
    Question,
    Run,
    Task,
)
from hub.main import app as hub_app
from hub.utils import short_id

PROJECT = "proj-test"
PREFIX = "/api/v1/projects/{project_id}/"
AGENTS = ("alpha", "beta")
ROUNDS = 2
T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)

#: Routes not counted, each with why. Only what this test cannot answer in-process belongs here.
NOT_COUNTED: Dict[str, str] = {
    "events": "the live event stream: it never answers, it streams",
}

#: Query strings for the routes that require one; a route answering 422 is refused below.
PARAMS: Dict[str, str] = {
    "agents/agent-context": "agent=alpha",
    "queue-status": "agent=alpha&agent=beta",
    "thread/knot": "key=knot-none",
    "project/spec": "path=spec/changes/none/spec.json",
    "project/spec/last-build": "path=spec/changes/none/spec.json",
    "manager/jobs/build-retrospective/retrospectives": "path=spec/changes/none/spec.json",
    "manager/jobs/pre-mortem/pre-mortems": "path=spec/changes/none/spec.json",
    "vault/warnings": "path=spec/changes/none/spec.json",
    "vault/search": "q=round",
    "workspace/file": "path=README.md",
    "history/preview": "kind=agent_output&window_days=1",
}

#: Routes whose statements grow with the fixture today, each with why. A debt, not an exemption to
#: add to: fix the route rather than list a new one.
GROWS: Dict[str, str] = {
    # `task_stage.review_waits` calls `project_checks.review_wait` per completed task, and each
    # call reads the project row again (`session.get` misses: the identity map holds it weakly);
    # with a main branch and review checks configured each call also reads its check runs. It
    # grows with tasks awaiting review -- open work, not history -- which this fixture piles up.
    "tasks": "one review_wait per completed task (task_stage.review_waits)",
    "tasks/board": "one review_wait per completed task (task_stage.review_waits)",
}

_IN_REQUEST = contextvars.ContextVar("in_request", default=False)


def _project_routes(application) -> list:
    paths = application.openapi()["paths"]
    return sorted(
        path[len(PREFIX) :]
        for path, operations in paths.items()
        if "get" in operations and path.startswith(PREFIX) and "{" not in path[len(PREFIX) :]
    )


async def _sync_agents(app, auth_headers):
    response = await app.post(
        f"/api/v1/projects/{PROJECT}/session/sync",
        json={"data": {"agents": {name: {"runner": "manual"} for name in AGENTS}}},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text


async def _add_history(rounds: int, start: int) -> None:
    """`rounds` rounds of ordinary history, each one of every kind a screen lists, per agent."""
    statuses = ("pending", "in_progress", "completed", "approved", "revision_needed")
    async with async_session_factory() as db:
        for n in range(start, start + rounds):
            at = T0 + timedelta(hours=n)
            build_id = f"build-{short_id()}"
            db.add(
                Build(
                    id=build_id,
                    project_id=PROJECT,
                    document_id=f"spdoc-{short_id()}",
                    state="finished",
                    driver="hand",
                    level="reviewed",
                    builders=[],
                    reviewers=[],
                )
            )
            for agent in AGENTS:
                conversation = new_conversation(project_id=PROJECT, agent=agent, origin="operator")
                conversation.title = f"Thread {n}"
                db.add(conversation)
                run_id = f"run-{short_id()}"
                db.add(
                    Run(
                        id=run_id,
                        project_id=PROJECT,
                        agent=agent,
                        conversation_id=conversation.id,
                        session_id=f"s-{n}",
                        status="completed",
                        started_at=at,
                        ended_at=at + timedelta(minutes=1),
                    )
                )
                for i in range(3):
                    db.add(
                        AgentOutput(
                            id=f"out-{short_id()}",
                            project_id=PROJECT,
                            agent=agent,
                            conversation_id=conversation.id,
                            session_id=f"s-{n}",
                            content=f"line {i}",
                            timestamp=at + timedelta(seconds=i),
                        )
                    )
                message_id = f"msg-{short_id()}"
                db.add(
                    Message(
                        id=message_id,
                        project_id=PROJECT,
                        sender="operator",
                        recipient=agent,
                        subject=f"Round {n}",
                        content="hello",
                    )
                )
                db.add(
                    InboundQueueEntry(
                        id=f"inq-{short_id()}",
                        project_id=PROJECT,
                        agent=agent,
                        origin_type="operator",
                        content="hello",
                        hop_depth=0,
                        state="delivered",
                        delivered_in_run_id=run_id,
                        delivered_at=at,
                        message_id=message_id,
                        conversation_id=conversation.id,
                    )
                )
                db.add(
                    Question(
                        id=f"q-{short_id()}",
                        project_id=PROJECT,
                        from_agent=agent,
                        question="Which one?",
                        answered=True,
                        answer="This one",
                    )
                )
                for status in statuses:
                    db.add(
                        Task(
                            id=f"task-{short_id()}",
                            project_id=PROJECT,
                            title=f"{status} {n}",
                            status=status,
                            assignee=agent,
                            build_id=build_id,
                        )
                    )
                for event_type in ("run_started", "run_completed", "task_updated"):
                    db.add(
                        EventLog(
                            id=f"evt-{short_id()}",
                            project_id=PROJECT,
                            event_type=event_type,
                            agent=agent,
                            severity="info",
                            data={"run_id": run_id, "conversation_id": conversation.id},
                            timestamp=at,
                        )
                    )
        await db.commit()


class _Statements:
    """SQL statements sent while `_IN_REQUEST` is set: the request being counted, and whatever
    task it starts, never background work another test left running."""

    def __init__(self):
        self.count = 0
        event.listen(engine.sync_engine, "before_cursor_execute", self._seen)

    def _seen(self, *_):
        if _IN_REQUEST.get():
            self.count += 1

    def close(self):
        event.remove(engine.sync_engine, "before_cursor_execute", self._seen)


async def _counts(app, auth_headers, routes) -> Dict[str, Tuple[int, int]]:
    """Each route's (status, statements), counted on its second answer. The poll memo is cleared
    before each answer, or a repeat would be served from it with no statement at all."""
    counter = _Statements()
    found: Dict[str, Tuple[int, int]] = {}
    try:
        for route in routes:
            url = f"/api/v1/projects/{PROJECT}/{route}"
            if route in PARAMS:
                url += f"?{PARAMS[route]}"
            read_memo.clear()
            await asyncio.wait_for(app.get(url, headers=auth_headers), 30)
            read_memo.clear()
            counter.count = 0
            token = _IN_REQUEST.set(True)
            try:
                response = await asyncio.wait_for(app.get(url, headers=auth_headers), 30)
            finally:
                _IN_REQUEST.reset(token)
            found[route] = (response.status_code, counter.count)
    finally:
        counter.close()
    return found


@pytest.mark.asyncio
async def test_project_reads_are_flat_in_history(app, auth_headers):
    routes = _project_routes(hub_app)
    assert len(routes) > 50, f"only {len(routes)} project routes found: the scan is broken"
    measured = [r for r in routes if r not in NOT_COUNTED]

    await _sync_agents(app, auth_headers)
    await _add_history(ROUNDS, 0)
    before = await _counts(app, auth_headers, measured)
    await _add_history(ROUNDS, ROUNDS)
    after = await _counts(app, auth_headers, measured)

    unanswered = {r: before[r][0] for r in measured if before[r][0] == 422 or before[r][0] >= 500}
    assert not unanswered, f"give these routes PARAMS, or fix them: {unanswered}"
    silent = [r for r in measured if before[r][1] == 0]
    assert not silent, f"no statement counted for {silent}: the count proves nothing for them"
    grew = {r: (before[r][1], after[r][1]) for r in measured if after[r][1] > before[r][1]}
    new = {r: counts for r, counts in grew.items() if r not in GROWS}
    assert not new, (
        "these routes' SQL grows with history (statements on the fixture, on twice it): a query "
        f"per item? Fix the route rather than listing it in GROWS: {new}"
    )
    paid = sorted(set(GROWS) - set(grew))
    assert not paid, f"these no longer grow, remove them from GROWS: {paid}"
    gone = sorted((set(GROWS) | set(NOT_COUNTED) | set(PARAMS)) - set(routes))
    assert not gone, f"no longer a project route, remove it here: {gone}"
