"""The operator applies or discards a settings proposal, all or nothing
(`agents-propose-settings-changes-the-operator-edits-and-applies`, task `apply-and-discard`).

Criteria: nothing-saved-on-refusal (FR-9), applied-once and apply-has-save-consequences (FR-10),
discard-changes-nothing (FR-11), the Hub half of edit-remove-no-add (FR-15) and of
overview-lists-and-acts (FR-14: Apply on a discarded proposal).
"""

import json
from typing import List, Optional

import pytest
from sqlalchemy import select

import hub.turn_scheduler as turn_scheduler
from hub import settings_proposals
from hub import settings_registry as registry
from hub.db.engine import async_session_factory
from hub.db.models import (
    Agent,
    Charter,
    InboundQueueEntry,
    Question,
    Run,
    Runner,
    SettingsProposal,
)
from hub.refused_capability import AGENT_JOBS, REFUSAL_CODE
from hub.sse import sse_manager

pytestmark = pytest.mark.asyncio

PROJECT = "proj-test"
SETTINGS = f"/api/v1/projects/{PROJECT}/settings"
PROPOSALS = f"/api/v1/projects/{PROJECT}/settings-proposals"
CHECK = "unit-tests"
TIMEOUT = f"project.checks.{CHECK}.timeout_seconds"
AGENT = "Developer"
AGENT_WAIT = f"agent.{AGENT}.permission_timeout_seconds"
MISSING_BRANCH = "no-such-branch"


async def _seed_check(app, auth_headers, timeout: int = 120) -> None:
    response = await app.put(
        SETTINGS,
        json={"checks": [{"name": CHECK, "command": "pytest", "timeout_seconds": timeout}]},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text


async def _propose(entries: List[tuple], conversation_id: Optional[str] = None) -> str:
    """A proposal of `(setting, value)` pairs, made as Hub code makes one."""
    async with async_session_factory() as session:
        proposal = await settings_proposals.create(
            session,
            PROJECT,
            source="agent" if conversation_id else "manager",
            from_agent=AGENT if conversation_id else None,
            conversation_id=conversation_id,
            entries=[
                {"setting": setting, "value": value, "purpose": f"why {setting}"}
                for setting, value in entries
            ],
        )
        return proposal.id


async def _every_setting() -> dict:
    """Every proposable setting's raw value, for a byte-for-byte comparison."""
    async with async_session_factory() as session:
        reader = registry.Reader(session, PROJECT)
        values = {}
        for address in await reader.every_address():
            values[address.setting] = (await reader.describe(address))["value"]
        return json.loads(json.dumps(values, sort_keys=True, default=str))


async def _setting(setting: str):
    async with async_session_factory() as session:
        reader = registry.Reader(session, PROJECT)
        return (await reader.describe(registry.parse(setting)))["value"]


async def _row(proposal_id: str) -> SettingsProposal:
    async with async_session_factory() as session:
        row = await session.get(SettingsProposal, proposal_id)
        assert row is not None
        return row


async def _apply(app, auth_headers, proposal_id: str, entries: List[tuple]):
    return await app.post(
        f"{PROPOSALS}/{proposal_id}/apply",
        json={"entries": [{"setting": s, "value": v} for s, v in entries]},
        headers=auth_headers,
    )


@pytest.fixture
def broadcasts(monkeypatch):
    """Every frame broadcast, recorded and still sent."""
    seen: list = []
    real = sse_manager.broadcast

    async def recording(project_id, event_type, data):
        seen.append((project_id, event_type, data))
        return await real(project_id, event_type, data)

    monkeypatch.setattr(sse_manager, "broadcast", recording)
    return seen


@pytest.fixture
def wakes(monkeypatch):
    """Every agent the Hub tries to wake. Recorded, not run: no turn is wanted here."""
    calls: list = []

    async def recording(project_id, agent):
        calls.append((project_id, agent))
        return None

    monkeypatch.setattr(turn_scheduler, "schedule_agent", recording)
    return calls


# ---------------------------------------------------------------------------
# nothing-saved-on-refusal (FR-9)
# ---------------------------------------------------------------------------


async def test_nothing_is_saved_when_one_setting_is_refused(app, auth_headers, add_agent):
    """A valid check timeout (the project route), a valid agent wait (the agents route) and a main
    branch that does not exist: none is saved, and only the main branch is named, with the very
    words the Settings screen answers for it."""
    await add_agent(AGENT)
    await _seed_check(app, auth_headers)
    screen = await app.put(SETTINGS, json={"main_branch": MISSING_BRANCH}, headers=auth_headers)
    assert screen.status_code == 400, screen.text
    proposal_id = await _propose(
        [(TIMEOUT, 300), (AGENT_WAIT, 300), ("project.main_branch", MISSING_BRANCH)]
    )
    before = await _every_setting()

    applied = await _apply(
        app,
        auth_headers,
        proposal_id,
        [(TIMEOUT, 300), (AGENT_WAIT, 300), ("project.main_branch", MISSING_BRANCH)],
    )

    assert applied.status_code == 422, applied.text
    detail = applied.json()["detail"]
    assert detail["code"] == "apply_refused"
    assert detail["refusals"] == [
        {
            "setting": "project.main_branch",
            "label": "Main branch",
            "reason": screen.json()["detail"],
        }
    ]
    assert await _every_setting() == before
    assert await _setting(TIMEOUT) == 120
    assert (await _row(proposal_id)).status == "open"


async def test_a_value_its_route_refuses_is_named_with_that_routes_reason(
    app, auth_headers, add_agent
):
    """The agents route refuses a wait above its bound; the check timeout beside it on another
    route is not saved either."""
    await add_agent(AGENT)
    await _seed_check(app, auth_headers)
    screen = await app.patch(
        f"/api/v1/projects/{PROJECT}/agents/{AGENT}",
        json={"permission_timeout_seconds": 5000},
        headers=auth_headers,
    )
    assert screen.status_code == 400, screen.text
    proposal_id = await _propose([(TIMEOUT, 300), (AGENT_WAIT, 60)])
    before = await _every_setting()

    applied = await _apply(app, auth_headers, proposal_id, [(TIMEOUT, 300), (AGENT_WAIT, 5000)])

    assert applied.status_code == 422, applied.text
    assert applied.json()["detail"]["refusals"] == [
        {
            "setting": AGENT_WAIT,
            "label": "A permission decision (seconds)",
            "reason": screen.json()["detail"],
        }
    ]
    assert await _every_setting() == before


async def test_a_value_of_the_wrong_type_is_refused_by_name(app, auth_headers):
    await _seed_check(app, auth_headers)
    proposal_id = await _propose([(TIMEOUT, 300), ("project.hop_budget", 7)])
    before = await _every_setting()

    applied = await _apply(
        app, auth_headers, proposal_id, [(TIMEOUT, "five minutes"), ("project.hop_budget", 7)]
    )

    assert applied.status_code == 422, applied.text
    refusals = applied.json()["detail"]["refusals"]
    assert [r["setting"] for r in refusals] == [TIMEOUT]
    assert "timeout_seconds" in refusals[0]["reason"]
    assert await _every_setting() == before


# ---------------------------------------------------------------------------
# applied-once and apply-has-save-consequences (FR-10)
# ---------------------------------------------------------------------------


async def test_applied_once_records_who_and_when_and_refuses_again(
    app, auth_headers, add_agent, broadcasts
):
    await add_agent(AGENT)
    await _seed_check(app, auth_headers)
    proposal_id = await _propose([(TIMEOUT, 300), (AGENT_WAIT, 90)])

    applied = await _apply(app, auth_headers, proposal_id, [(TIMEOUT, 300), (AGENT_WAIT, 90)])

    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["status"] == "applied"
    assert body["decided_by"] == "operator"
    assert body["decided_at"]
    assert body["warnings"] == []
    assert [(e["setting"], e["applied"], e["applied_value"]) for e in body["entries"]] == [
        (TIMEOUT, True, 300),
        (AGENT_WAIT, True, 90),
    ]
    assert await _setting(TIMEOUT) == 300
    assert await _setting(AGENT_WAIT) == 90
    assert (PROJECT, "settings_proposal_decided", {"id": proposal_id, "status": "applied"}) in (
        broadcasts
    )

    again = await _apply(app, auth_headers, proposal_id, [(TIMEOUT, 300), (AGENT_WAIT, 90)])
    edited = await _apply(app, auth_headers, proposal_id, [(TIMEOUT, 450)])

    for refused in (again, edited):
        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail["code"] == "proposal_not_open"
        assert detail["proposal"]["status"] == "applied"
        assert detail["proposal"]["decided_by"] == "operator"
        assert detail["proposal"]["decided_at"] == body["decided_at"]
    assert await _setting(TIMEOUT) == 300
    discarded = await app.post(f"{PROPOSALS}/{proposal_id}/discard", headers=auth_headers)
    assert discarded.status_code == 409, discarded.text


async def test_applying_allow_agent_jobs_settles_the_question_as_the_settings_screen_does(
    app, auth_headers, wakes, broadcasts
):
    """The same answer, queued message and wake as turning it on in Settings
    (test_refused_capability's F597 test), and `project_settings_updated` broadcast."""
    async with async_session_factory() as session:
        session.add(
            Run(
                id="run-refused",
                project_id=PROJECT,
                agent="lead",
                status="running",
                turn_depth=0,
            )
        )
        await session.commit()
    refused = await app.post(
        f"/api/v1/projects/{PROJECT}/jobs",
        headers={**auth_headers, "X-AgentWeave-Agent": "lead", "X-AgentWeave-Run": "run-refused"},
        json={
            "name": "nightly",
            "agent": "lead",
            "message": "run tests",
            "cron": "0 2 * * *",
            "session_mode": "new",
        },
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["code"] == REFUSAL_CODE
    question_id = refused.json()["detail"]["question_id"]
    async with async_session_factory() as session:
        run = await session.get(Run, "run-refused")
        run.status = "completed"
        await session.commit()
    proposal_id = await _propose([("project.allow_agent_jobs", True)])

    applied = await _apply(app, auth_headers, proposal_id, [("project.allow_agent_jobs", True)])

    assert applied.status_code == 200, applied.text
    async with async_session_factory() as session:
        record = await session.get(Question, question_id)
        queued = (
            (
                await session.execute(
                    select(InboundQueueEntry).where(
                        InboundQueueEntry.project_id == PROJECT, InboundQueueEntry.agent == "lead"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert record.subject_key == AGENT_JOBS.subject_key
    assert record.answered is True
    assert record.answer_labels == ["Enabled it — go ahead"]
    assert "allow_agent_jobs" in record.answer
    assert len(queued) == 1 and "Enabled it — go ahead" in queued[0].content
    assert (PROJECT, "lead") in wakes
    updated = [data for _, kind, data in broadcasts if kind == "project_settings_updated"]
    assert len(updated) == 1 and updated[0]["allow_agent_jobs"] is True


async def test_one_apply_saves_through_every_route_it_names(app, auth_headers, add_agent):
    """Settings on the project, agents, runners, charters, jobs and manager-jobs routes in one
    Apply: each holds the applied value afterwards."""
    await add_agent(AGENT)
    await _seed_check(app, auth_headers)
    async with async_session_factory() as session:
        runner = (
            (await session.execute(select(Runner).where(Runner.project_id == PROJECT)))
            .scalars()
            .first()
        )
        charter = (
            (await session.execute(select(Charter).where(Charter.project_id == PROJECT)))
            .scalars()
            .first()
        )
    assert runner is not None and charter is not None
    created = await app.post(
        f"/api/v1/projects/{PROJECT}/jobs",
        json={"name": "nightly", "agent": AGENT, "message": "go", "cron": "0 3 * * *"},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    entries = [
        (TIMEOUT, 240),
        ("project.hop_budget", 9),
        (AGENT_WAIT, 45),
        (f"agent.{AGENT}.config.read_only", True),
        (f"runner.{runner.id}.name", "renamed-by-proposal"),
        (f"charter.{charter.id}.content", "Be brief."),
        ("manager_job.chapters.enabled", False),
        (f"job.{job_id}.message", "go, and report"),
        (f"job.{job_id}.cron", "0 4 * * *"),
    ]
    proposal_id = await _propose(entries)

    applied = await _apply(app, auth_headers, proposal_id, entries)

    assert applied.status_code == 200, applied.text
    for setting, value in entries:
        assert await _setting(setting) == value, setting
    async with async_session_factory() as session:
        agent = (
            (
                await session.execute(
                    select(Agent).where(Agent.project_id == PROJECT, Agent.name == AGENT)
                )
            )
            .scalars()
            .one()
        )
    assert agent.config["read_only"] is True


# ---------------------------------------------------------------------------
# discard-changes-nothing (FR-11)
# ---------------------------------------------------------------------------


async def test_discard_changes_nothing_and_apply_is_then_refused(app, auth_headers, broadcasts):
    await _seed_check(app, auth_headers)
    proposal_id = await _propose([(TIMEOUT, 300), ("project.hop_budget", 9)])
    before = await _every_setting()

    discarded = await app.post(f"{PROPOSALS}/{proposal_id}/discard", headers=auth_headers)

    assert discarded.status_code == 200, discarded.text
    body = discarded.json()
    assert body["status"] == "discarded"
    assert body["decided_by"] == "operator" and body["decided_at"]
    assert all(entry["applied"] is False for entry in body["entries"])
    assert (PROJECT, "settings_proposal_decided", {"id": proposal_id, "status": "discarded"}) in (
        broadcasts
    )
    assert await _every_setting() == before

    applied = await _apply(app, auth_headers, proposal_id, [(TIMEOUT, 300)])

    assert applied.status_code == 409, applied.text
    assert applied.json()["detail"]["code"] == "proposal_not_open"
    assert applied.json()["detail"]["proposal"]["status"] == "discarded"
    assert await _every_setting() == before
    again = await app.post(f"{PROPOSALS}/{proposal_id}/discard", headers=auth_headers)
    assert again.status_code == 409, again.text


# ---------------------------------------------------------------------------
# edit-remove-no-add (FR-15), Hub half
# ---------------------------------------------------------------------------


async def test_apply_saves_only_the_rows_left_with_their_edited_values(
    app, auth_headers, add_agent
):
    await add_agent(AGENT)
    await _seed_check(app, auth_headers)
    proposal_id = await _propose([(TIMEOUT, 300), (AGENT_WAIT, 90)])
    agent_wait_before = await _setting(AGENT_WAIT)

    applied = await _apply(app, auth_headers, proposal_id, [(TIMEOUT, 450)])

    assert applied.status_code == 200, applied.text
    assert await _setting(TIMEOUT) == 450
    assert await _setting(AGENT_WAIT) == agent_wait_before
    entries = {entry["setting"]: entry for entry in applied.json()["entries"]}
    assert (entries[TIMEOUT]["applied"], entries[TIMEOUT]["applied_value"]) == (True, 450)
    assert entries[TIMEOUT]["proposed_value"] == 300
    assert (entries[AGENT_WAIT]["applied"], entries[AGENT_WAIT]["applied_value"]) == (False, None)


async def test_apply_with_no_row_left_or_an_added_setting_is_refused(app, auth_headers):
    await _seed_check(app, auth_headers)
    proposal_id = await _propose([(TIMEOUT, 300)])
    before = await _every_setting()

    empty = await _apply(app, auth_headers, proposal_id, [])
    added = await _apply(
        app, auth_headers, proposal_id, [(TIMEOUT, 300), ("project.hop_budget", 9)]
    )

    assert empty.status_code == 422, empty.text
    assert empty.json()["detail"]["code"] == "no_entries"
    assert added.status_code == 422, added.text
    assert added.json()["detail"]["code"] == "setting_not_in_proposal"
    assert added.json()["detail"]["setting"] == "project.hop_budget"
    assert await _every_setting() == before
    assert (await _row(proposal_id)).status == "open"


async def test_a_cleared_value_is_saved_as_null_and_recorded_applied(app, auth_headers, add_agent):
    """`applied` tells a setting cleared through the proposal from a removed row (D4)."""
    await add_agent(AGENT, permission_timeout_seconds=120)
    proposal_id = await _propose([(AGENT_WAIT, 60)])

    applied = await _apply(app, auth_headers, proposal_id, [(AGENT_WAIT, None)])

    assert applied.status_code == 200, applied.text
    assert await _setting(AGENT_WAIT) is None
    entry = applied.json()["entries"][0]
    assert (entry["applied"], entry["applied_value"]) == (True, None)


# ---------------------------------------------------------------------------
# overview-lists-and-acts (FR-14), Hub half
# ---------------------------------------------------------------------------


async def test_overview_lists_both_and_apply_after_a_discard_elsewhere_is_refused(
    app, auth_headers, add_agent
):
    """One proposal from a conversation and one from outside any: both listed until the first is
    discarded; a stale view's Apply on it is then 409 carrying the discarded proposal."""
    await add_agent(AGENT)
    await _seed_check(app, auth_headers)
    in_thread = await _propose([(TIMEOUT, 300)], conversation_id="conv-sprop")
    outside = await _propose([("project.hop_budget", 9)])

    listed = await app.get(PROPOSALS, headers=auth_headers)
    assert listed.status_code == 200, listed.text
    assert {p["id"] for p in listed.json()["proposals"]} == {in_thread, outside}

    discarded = await app.post(f"{PROPOSALS}/{in_thread}/discard", headers=auth_headers)
    assert discarded.status_code == 200, discarded.text
    listed = await app.get(PROPOSALS, headers=auth_headers)
    assert [p["id"] for p in listed.json()["proposals"]] == [outside]

    stale = await _apply(app, auth_headers, in_thread, [(TIMEOUT, 300)])
    assert stale.status_code == 409, stale.text
    proposal = stale.json()["detail"]["proposal"]
    assert (proposal["id"], proposal["status"], proposal["conversation_id"]) == (
        in_thread,
        "discarded",
        "conv-sprop",
    )
    assert await _setting(TIMEOUT) == 120
