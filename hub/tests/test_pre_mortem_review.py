"""Reviewers see the pre-mortem's findings and name the one a send-back matches.

`the-pre-mortem-is-grounded-in-this-project-s-past-failures`, task `reviewer-names-finding`: FR-7
(review-briefing-lists-findings), FR-8 (finding-recorded, bad-finding-refused) and FR-9
(omitted-reads-not-answered). Firings are written as the pre-mortem records them -- one
`manager_job_fired` event per firing, its `pass` in the data -- and the send-back goes through the
agent route `update_task` calls, as the reviewer's run.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from hub import manager, pre_mortem, review_turn
from hub.api.v1.agents import _render_hub_agent_context
from hub.dashboard_query import run_query
from hub.db.engine import async_session_factory
from hub.db.models import Agent, AIJob, EventLog, Loop, SpecDocument, Task, TaskTransition
from hub.scheduler import _compose_loop_briefing

from . import test_every_send_back_says_why as says_why
from .test_every_send_back_says_why import AGENT_TASKS, _status, _under_review

pytestmark = pytest.mark.asyncio

P = "proj-test"
DOC = "spdoc-pmr"
OTHER_DOC = "spdoc-pmr-other"
NOTES = "The cache key ignores the project, so the second project read the first one's verdict."

#: The reviewer's running turn and its credentials, as the send-back-reason tests have it.
reviewer = says_why.reviewer

REQUIREMENTS_STORIES = (
    "The cache key ignores the project, so two projects share a verdict.",
    "The 404 for a trailing slash is never checked, and the UI links one.",
    "A failed migration leaves the column nullable on SQLite only.",
)
BUILD_STORIES = ("The task edits scheduler.py but its test never composes a review briefing.",)


def _finding(story: str) -> dict:
    return {"kind": 3, "story": story, "requirement": "FR-1", "cites": [], "from_history": False}


async def _document(document_id: str = DOC) -> None:
    async with async_session_factory() as db:
        db.add(
            SpecDocument(
                id=document_id,
                project_id=P,
                path=f"spec/changes/{document_id}/spec.json",
                title=document_id,
                kind="change-spec",
                phase="approved",
            )
        )
        await db.commit()


async def _firing(
    document_id: str,
    pass_: str,
    stories,
    *,
    firing_id: str,
    age_minutes: int = 0,
    outcome: str = "written",
) -> str:
    """One pre-mortem firing of *document_id*, recorded as `manager.record_firing` shapes it."""
    async with async_session_factory() as db:
        db.add(
            EventLog(
                id=firing_id,
                project_id=P,
                event_type=manager.FIRED_EVENT,
                data={
                    "job": pre_mortem.JOB,
                    "trigger": pre_mortem.REQUESTED,
                    "subject": {"document": document_id},
                    "outcome": outcome,
                    "pass": pass_,
                    "prompt_version": pre_mortem.PROMPT_VERSIONS[pass_],
                    "findings": [_finding(story) for story in stories],
                },
                timestamp=datetime.now(timezone.utc) - timedelta(minutes=age_minutes),
            )
        )
        await db.commit()
    return firing_id


async def _task_of(app, auth_headers, document_id: str = DOC) -> str:
    """A task under review, of *document_id*."""
    task_id = await _under_review(app, auth_headers)
    async with async_session_factory() as db:
        (await db.get(Task, task_id)).spec_document_id = document_id
        await db.commit()
    return task_id


async def _send_back(app, headers, task_id, **extra):
    body = {
        "status": "revision_needed",
        "reason_class": "defect",
        "fault_side": "work",
        "notes": NOTES,
        **extra,
    }
    return await app.patch(f"{AGENT_TASKS}/{task_id}", json=body, headers=headers)


async def _named_events():
    async with async_session_factory() as db:
        return list(
            (
                await db.execute(
                    select(EventLog)
                    .where(EventLog.event_type == pre_mortem.NAMED_EVENT)
                    .order_by(EventLog.timestamp, EventLog.id)
                )
            ).scalars()
        )


async def _send_back_rows(task_id: str):
    async with async_session_factory() as db:
        return list(
            (
                await db.execute(
                    select(TaskTransition)
                    .where(
                        TaskTransition.task_id == task_id,
                        TaskTransition.to_status == "revision_needed",
                    )
                    .order_by(TaskTransition.sequence)
                )
            ).scalars()
        )


async def _review_briefing(task_id: str) -> str:
    """The briefing a flow's review run on *task_id* is given."""
    async with async_session_factory() as db:
        db.add(
            AIJob(
                id="job-pmr",
                project_id=P,
                name="pmr flow",
                agent="reviewer",
                message="work the queue",
                cron="*/5 * * * *",
                session_mode="new",
                enabled=False,
            )
        )
        await db.flush()
        loop = Loop(id="loop-pmr", project_id=P, job_id="job-pmr", spec_document_id=DOC)
        db.add(loop)
        await db.flush()
        task = await db.get(Task, task_id)
        return await _compose_loop_briefing(db, loop, task, None, is_review=True, agent="reviewer")


#: What the dashboard reads: each send-back on a task of a document with findings, with the answer
#: its reviewer gave -- `named`, `none`, or not answered when no row names the transition (FR-9).
DASHBOARD_QUERY = """
select t.id as transition_id,
       coalesce(json_extract(e.data, '$.answer'), 'not answered') as answer,
       json_extract(e.data, '$.firing') as firing,
       json_extract(e.data, '$.finding') as finding
from task_transitions t
join tasks k on k.id = t.task_id
left join event_logs e
  on e.event_type = 'pre_mortem_finding_named'
 and json_extract(e.data, '$.transition_id') = t.id
where t.to_status = 'revision_needed'
  and k.spec_document_id in (
    select json_extract(f.data, '$.subject.document') from event_logs f
    where f.event_type = 'manager_job_fired' and json_extract(f.data, '$.job') = 'pre-mortem'
      and json_extract(f.data, '$.outcome') = 'written'
  )
order by t.sequence
"""


async def _dashboard() -> dict:
    """The dashboard query's answer, by transition id: `[answer, firing, finding]`."""
    result = await run_query(P, DASHBOARD_QUERY)
    return {row[0]: list(row[1:]) for row in result["rows"]}


# --- review-briefing-lists-findings -----------------------------------------------------------


async def test_the_review_briefing_lists_each_passes_newest_findings_and_the_instruction(
    app, auth_headers
):
    await _document()
    await _firing(
        DOC,
        "requirements",
        ("An old story nobody should see.",),
        firing_id="evt-old",
        age_minutes=30,
    )
    requirements = await _firing(
        DOC, "requirements", REQUIREMENTS_STORIES, firing_id="evt-req", age_minutes=20
    )
    build = await _firing(DOC, "build", BUILD_STORIES, firing_id="evt-build", age_minutes=10)
    # A failed firing after them does not displace the written ones.
    await _firing(DOC, "build", (), firing_id="evt-failed", outcome="failed")
    task_id = await _task_of(app, auth_headers)

    text = await _review_briefing(task_id)

    assert text.count(pre_mortem.REVIEW_HEADING) == 1
    block = text[text.index(pre_mortem.REVIEW_HEADING) :]
    block = block[: block.index("\n\n", len(pre_mortem.REVIEW_HEADING) + 2)]
    assert f"The requirements pass, firing `{requirements}`" in block
    assert f"The build pass, firing `{build}`" in block
    for number, story in enumerate(REQUIREMENTS_STORIES, start=1):
        assert f"  {number}. [kind 3] FR-1: {story}" in block
    assert f"  1. [kind 3] FR-1: {BUILD_STORIES[0]}" in block
    assert "An old story" not in block and "evt-old" not in block
    assert "pre_mortem_finding=" in block and '"none"' in block


async def _review_turn_context(task_id: str) -> str:
    """The turn context of a review run on *task_id* handed out with no loop briefing: by naming
    its checker, or by a lead."""
    async with async_session_factory() as db:
        agent_row = (
            await db.execute(select(Agent).where(Agent.project_id == P, Agent.name == "reviewer"))
        ).scalar_one_or_none()
        rendered = await _render_hub_agent_context(
            agent="reviewer",
            project_id=P,
            db=db,
            session_data=None,
            agent_row=agent_row,
            work_dir="/work",
            review=review_turn.ReviewContext(
                task_id=task_id,
                task_title="the task",
                reviewer="reviewer",
                commit_sha="c" * 40,
                evidence_id="ev-1",
                workspace=Path("/does/not/matter"),
            ),
        )
    return rendered["context"]


async def test_a_review_handed_out_without_a_loop_briefing_is_shown_the_findings(app, auth_headers):
    # Drive d1208 (2026-12-08): a review the operator handed out by naming the checker was given
    # no loop briefing, so its reviewer never saw the findings and named none.
    await _document()
    build = await _firing(DOC, "build", BUILD_STORIES, firing_id="evt-build")
    task_id = await _task_of(app, auth_headers)

    text = await _review_turn_context(task_id)

    assert text.count(pre_mortem.REVIEW_HEADING) == 1
    assert f"The build pass, firing `{build}`" in text
    assert f"  1. [kind 3] FR-1: {BUILD_STORIES[0]}" in text
    assert "pre_mortem_finding=" in text


async def test_a_briefing_for_a_document_with_no_findings_has_no_findings_section(
    app, auth_headers
):
    await _document()
    await _firing(DOC, "requirements", (), firing_id="evt-empty", outcome="empty")
    task_id = await _task_of(app, auth_headers)

    assert pre_mortem.REVIEW_HEADING not in await _review_briefing(task_id)
    assert pre_mortem.REVIEW_HEADING not in await _review_turn_context(task_id)


# --- finding-recorded ---------------------------------------------------------------------------


async def test_a_send_back_naming_a_finding_and_one_naming_none_are_recorded_and_read(
    app, auth_headers, reviewer
):
    await _document()
    firing = await _firing(DOC, "requirements", REQUIREMENTS_STORIES, firing_id="evt-three")
    named_task = await _task_of(app, auth_headers)
    none_task = await _task_of(app, auth_headers)

    sent = await _send_back(
        app, reviewer, named_task, pre_mortem_finding={"firing": firing, "finding": 2}
    )
    assert sent.status_code == 200, sent.text
    sent = await _send_back(app, reviewer, none_task, pre_mortem_finding="none")
    assert sent.status_code == 200, sent.text

    [named_back] = await _send_back_rows(named_task)
    [none_back] = await _send_back_rows(none_task)
    by_transition = {row.data["transition_id"]: row for row in await _named_events()}
    assert by_transition[named_back.id].data == {
        "task_id": named_task,
        "transition_id": named_back.id,
        "document": DOC,
        "firing": firing,
        "finding": 2,
        "answer": "named",
    }
    assert by_transition[named_back.id].agent == "reviewer"
    assert by_transition[none_back.id].data["answer"] == "none"
    assert by_transition[none_back.id].data["firing"] is None

    rows = await _dashboard()
    assert rows[named_back.id] == ["named", firing, 2]
    assert rows[none_back.id] == ["none", None, None]


# --- bad-finding-refused ------------------------------------------------------------------------


async def test_a_firing_of_another_document_a_missing_finding_and_an_approval_are_refused(
    app, auth_headers, reviewer
):
    await _document()
    await _document(OTHER_DOC)
    firing = await _firing(DOC, "requirements", REQUIREMENTS_STORIES, firing_id="evt-mine")
    elsewhere = await _firing(
        OTHER_DOC, "requirements", REQUIREMENTS_STORIES, firing_id="evt-theirs"
    )
    task_id = await _task_of(app, auth_headers)

    other = await _send_back(
        app, reviewer, task_id, pre_mortem_finding={"firing": elsewhere, "finding": 1}
    )
    assert other.status_code == 422, other.text
    assert other.json()["detail"]["code"] == "pre_mortem_firing_unknown"
    assert elsewhere in other.json()["detail"]["message"]

    nine = await _send_back(
        app, reviewer, task_id, pre_mortem_finding={"firing": firing, "finding": 9}
    )
    assert nine.status_code == 422, nine.text
    assert nine.json()["detail"]["code"] == "pre_mortem_finding_unknown"
    assert "1 to 3" in nine.json()["detail"]["message"]

    approving = await app.patch(
        f"{AGENT_TASKS}/{task_id}",
        json={"status": "approved", "notes": "fine", "pre_mortem_finding": "none"},
        headers=reviewer,
    )
    assert approving.status_code == 422, approving.text
    assert approving.json()["detail"]["code"] == "pre_mortem_finding_not_a_send_back"

    assert await _status(task_id) == "under_review"
    assert await _send_back_rows(task_id) == []
    assert await _named_events() == []


# --- omitted-reads-not-answered -----------------------------------------------------------------


async def test_an_omitted_answer_moves_the_task_and_reads_as_not_answered(
    app, auth_headers, reviewer
):
    await _document()
    await _firing(DOC, "requirements", REQUIREMENTS_STORIES, firing_id="evt-omitted")
    task_id = await _task_of(app, auth_headers)

    sent = await _send_back(app, reviewer, task_id)
    assert sent.status_code == 200, sent.text

    assert await _status(task_id) == "revision_needed"
    assert await _named_events() == []
    [back] = await _send_back_rows(task_id)
    assert (await _dashboard())[back.id] == ["not answered", None, None]


# --- tool-surface-names-argument ----------------------------------------------------------------


async def test_the_served_update_task_names_pre_mortem_finding_with_its_description():
    from hub.mcp_server import mcp

    [tool] = [tool for tool in await mcp.list_tools() if tool.name == "update_task"]
    assert "pre_mortem_finding" in tool.parameters["properties"]
    # fastmcp >= 3.4 moves a docstring's Args into each parameter's schema description and
    # drops them from the tool's; older releases keep them in the tool's. Either is served.
    parameter = tool.parameters["properties"]["pre_mortem_finding"].get("description") or ""
    if parameter:
        documented = parameter
    else:
        _, marker, documented = tool.description.partition("pre_mortem_finding: ")
        assert marker, "pre_mortem_finding is not documented on the served update_task"
    assert documented.startswith('With "revision_needed"')
    assert '"none"' in documented
