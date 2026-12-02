"""`GET /api/v1/usage-windows` and `claude_billing` on the conversation read
(`spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate`, FR-16/FR-17, D5).

The reading is the newest Claude turn on the Hub, across projects, whose stored allowance carries
both `unifiedWindows`; the conversation read says how its latest Claude turn was billed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from hub.db.engine import async_session_factory
from hub.db.models import Conversation, Project, Run, TurnUsage

pytestmark = pytest.mark.asyncio

BASE = "/api/v1/projects/proj-test"
EPOCH_5H = 1789297800
EPOCH_7D = 1789308000
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


def _windows(five: float, seven: float) -> dict:
    return {
        "status": "allowed",
        "unifiedWindows": {
            "five_hour": {"utilization": five, "resetsAt": EPOCH_5H},
            "seven_day": {"utilization": seven, "resetsAt": EPOCH_7D},
        },
    }


async def _turn(
    project_id: str,
    run_id: str,
    *,
    allowance=None,
    runner: str = "claude",
    billing=None,
    age_minutes: int = 0,
    conversation_id=None,
    agent: str = "Dev",
) -> None:
    async with async_session_factory() as db:
        if await db.get(Project, project_id) is None:
            db.add(Project(id=project_id, name=project_id))
            await db.flush()
        db.add(Run(id=run_id, project_id=project_id, agent=agent, conversation_id=conversation_id))
        await db.flush()
        db.add(
            TurnUsage(
                id=f"tu-{run_id}",
                run_id=run_id,
                project_id=project_id,
                agent=agent,
                status="measured",
                runner=runner,
                total_tokens=10,
                allowance=allowance,
                billing=billing,
                observed_at=NOW - timedelta(minutes=age_minutes),
            )
        )
        await db.commit()


async def test_no_reading_before_any_claude_subscription_run(app, auth_headers) -> None:
    response = await app.get("/api/v1/usage-windows", headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"reading": None}


async def test_the_reading_is_the_newest_across_projects(app, auth_headers) -> None:
    await _turn("proj-older", "run-old", allowance=_windows(0.5, 0.9), age_minutes=30)
    await _turn("proj-newer", "run-new", allowance=_windows(0.03, 0.47), age_minutes=1)

    reading = (await app.get("/api/v1/usage-windows", headers=auth_headers)).json()["reading"]

    assert reading["source_project_id"] == "proj-newer"
    assert reading["five_hour"]["utilization"] == 0.03
    assert reading["seven_day"]["utilization"] == 0.47
    assert datetime.fromisoformat(reading["five_hour"]["resets_at"]) == datetime.fromtimestamp(
        EPOCH_5H, tz=timezone.utc
    )
    assert datetime.fromisoformat(reading["seven_day"]["resets_at"]) == datetime.fromtimestamp(
        EPOCH_7D, tz=timezone.utc
    )
    assert datetime.fromisoformat(reading["observed_at"]) == NOW - timedelta(minutes=1)


async def test_newer_turns_without_windows_or_on_other_runners_are_skipped(
    app, auth_headers
) -> None:
    await _turn("proj-a", "run-has", allowance=_windows(0.2, 0.3), age_minutes=60)
    await _turn("proj-a", "run-bare", allowance={"status": "allowed"}, age_minutes=5)
    await _turn("proj-a", "run-none", allowance=None, age_minutes=4)
    await _turn("proj-a", "run-codex", allowance=_windows(0.9, 0.9), runner="codex", age_minutes=1)

    reading = (await app.get("/api/v1/usage-windows", headers=auth_headers)).json()["reading"]

    assert reading["five_hour"]["utilization"] == 0.2


async def test_a_reading_missing_one_window_is_not_served(app, auth_headers) -> None:
    half = {"unifiedWindows": {"five_hour": {"utilization": 0.1, "resetsAt": EPOCH_5H}}}
    await _turn("proj-a", "run-half", allowance=half)

    assert (await app.get("/api/v1/usage-windows", headers=auth_headers)).json() == {
        "reading": None
    }


async def test_the_route_needs_the_operator(app) -> None:
    response = await app.get("/api/v1/usage-windows")
    assert response.status_code in (401, 403)


async def test_the_conversation_read_names_how_its_claude_turn_was_billed(
    app, auth_headers
) -> None:
    async with async_session_factory() as db:
        for conv in ("conv-sub", "conv-key", "conv-codex", "conv-none"):
            db.add(Conversation(id=conv, project_id="proj-test", agent=conv))
        await db.commit()
    await _turn(
        "proj-test", "run-sub", billing="subscription", conversation_id="conv-sub", agent="conv-sub"
    )
    await _turn(
        "proj-test", "run-key", billing="api_key", conversation_id="conv-key", agent="conv-key"
    )
    await _turn(
        "proj-test", "run-codex", runner="codex", conversation_id="conv-codex", agent="conv-codex"
    )

    seen = {}
    for agent in ("conv-sub", "conv-key", "conv-codex", "conv-none"):
        listed = await app.get(f"{BASE}/agent/{agent}/conversations", headers=auth_headers)
        assert listed.status_code == 200, listed.text
        seen[agent] = listed.json()[0]["claude_billing"]

    assert seen == {
        "conv-sub": "subscription",
        "conv-key": "api_key",
        "conv-codex": None,
        "conv-none": None,
    }
